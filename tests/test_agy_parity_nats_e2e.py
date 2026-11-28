"""Drive the RC widget and the MC frame through a loopback NATS server."""

from datetime import datetime, timedelta
import json
from pathlib import Path
import shutil
import sys
import threading
import time
from types import SimpleNamespace

import pytest

import agy_information
import main
import mc_frame_remote_runtime
from agy_acp import AgyAcpClient
from codex_worker_client import CodexWorkerClient
from codex_worker_process import CodexWorkerRuntime
from codex_worker_protocol import decode_worker_line
from test_chat_tool_settings_ui_automation import choose
from test_history_ui_automation import _AltAEvent
from test_mobile_desktop_clear_context_e2e import _choose_free_port, _run_with_wx_yield


ACP_FIXTURE = Path(__file__).parent / "fixtures" / "agy_parity_acp.py"
DESKTOP_MODELS = {
    "codex": ("Codex", "Codex phone choice", "Codex desktop choice"),
    "agy": ("AGY", "Gemini fixture", "Claude fixture"),
    "kimi": ("Kimi Code", "Kimi phone choice", "Kimi desktop choice"),
}


def select_desktop_defaults(frame, monkeypatch, wait_for_wx):
    monkeypatch.setattr("mc_frame_tool_settings.CodexAppServerClient.read_tool_settings_catalog", lambda _: {
        "models": [{"model": "fixture-codex-a", "displayName": DESKTOP_MODELS["codex"][1]},
                   {"model": "fixture-codex-b", "displayName": DESKTOP_MODELS["codex"][2]}],
        "modes": [], "default_model": "fixture-codex-a",
    })
    monkeypatch.setattr("mc_frame_tool_settings.KimiServerClient.start", lambda _: None)
    monkeypatch.setattr("mc_frame_tool_settings.KimiServerClient.read_tool_settings_catalog", lambda _: {
        "models": [{"model": "fixture-kimi-a", "display_name": DESKTOP_MODELS["kimi"][1]},
                   {"model": "fixture-kimi-b", "display_name": DESKTOP_MODELS["kimi"][2]}],
        "default_model": "fixture-kimi-a",
    })
    monkeypatch.setattr("agy_settings.read_catalog", lambda *_: [
        {"id": "model", "category": "model", "current": "gemini-4-neon", "options": [
            {"value": "gemini-4-neon", "label": DESKTOP_MODELS["agy"][1]},
            {"value": "claude-fixture", "label": DESKTOP_MODELS["agy"][2]},
        ]},
    ])
    for tool, _, desktop_choice in DESKTOP_MODELS.values():
        choose(frame.tool_combo, tool)
        wait_for_wx(lambda: desktop_choice in frame.model_combo.GetItems(), f"{tool} desktop catalog")
        choose(frame.model_combo, desktop_choice)


def test_agy_parity_over_loopback_nats(frame, wx_app, tmp_path, monkeypatch, wait_for_wx):
    rc = Path(__file__).resolve().parents[2] / "rc"
    rc_test = "test/agy_parity_loopback_test.dart"
    flutter = shutil.which("flutter.bat") or shutil.which("flutter")
    if not flutter or not (rc / ".dart_tool" / "package_config.json").is_file() or not (rc / rc_test).is_file():
        pytest.skip("requires the sibling RC test and resolved Flutter packages")

    workspace = tmp_path / "agy-project"
    workspace.mkdir()
    monkeypatch.setenv("MC_AGY_EXECUTABLE", sys._base_executable)
    monkeypatch.setattr(AgyAcpClient, "command", staticmethod(
        lambda executable: [executable, "-u", str(ACP_FIXTURE), str(workspace)],
    ))
    monkeypatch.setattr(main, "openrouter_api_key_for_app", lambda: "parity-fixture")

    class TitleProvider:
        def __init__(self, **_):
            pass

        def generate_chat_title(self, _):
            return "跨端用量验收"

    monkeypatch.setattr(main, "ChatClient", TitleProvider)

    def query_quota(command, **_):
        assert command[1:3] == ["--print", "/usage"]
        deadline = time.monotonic() + 20
        while not (workspace / "release-quota").exists() and time.monotonic() < deadline:
            time.sleep(.02)
        local_reset = (datetime.now().astimezone() + timedelta(hours=2)).isoformat()
        weekly_reset = (datetime.now().astimezone() + timedelta(days=1)).isoformat()
        return SimpleNamespace(returncode=0, stderr="", stdout="\n".join([
            f"Gemini Models\tWeekly Limit Remaining\t70%\t{weekly_reset}",
            f"Gemini Models\tFive Hour Limit Remaining\t83%\t{local_reset}",
            "Claude and GPT models\tWeekly Limit Remaining\t100%\t1970-01-01T00:00:00Z",
            "Claude and GPT models\tFive Hour Limit Remaining\t100%\t1970-01-01T00:00:00Z",
        ]))

    monkeypatch.setattr(agy_information, "subprocess", SimpleNamespace(run=query_quota, DEVNULL=-3))
    token = "agy-parity-test-token"
    tcp_port = _choose_free_port(4632)
    websocket_port = _choose_free_port(19180)
    monkeypatch.setenv("REMOTE_CONTROL_NATS_PORT", str(tcp_port))
    monkeypatch.setattr(mc_frame_remote_runtime, "DEFAULT_REMOTE_NATS_WEBSOCKET_PORT", websocket_port)
    monkeypatch.setattr(frame, "remote_control_pair_id", "default")
    # The real desktop transport advertises every command on the normal start path.
    # A cloud origin bridge is outside this isolated loopback setup.
    monkeypatch.setattr(frame, "_ensure_cloudflared_origin_bridge", lambda: None)
    frame.Show()
    select_desktop_defaults(frame, monkeypatch, wait_for_wx)
    frame._start_remote_nats_server_if_configured(token=token, host="127.0.0.1")
    transport = getattr(frame, "_remote_nats_transport", None)
    server = getattr(frame, "_remote_nats_process", None)
    assert transport is not None and server is not None, frame.GetStatusBar().GetStatusText()

    desktop_clear = []

    def yield_to_desktop():
        wx_app.Yield()
        if not desktop_clear and (workspace / "desktop-clear").exists():
            desktop_clear.append(frame.active_chat_id)
            frame._on_char_hook(_AltAEvent(frame.input_edit))
            assert frame.active_chat_id in frame._shortcut_clear_pending, frame.GetStatusBar().GetStatusText()
        for tool, (_, phone_choice, _) in DESKTOP_MODELS.items():
            for action in ("observe", "change"):
                signal = workspace / f"{action}-{tool}"
                receipt = workspace / f"{action}-{tool}-done"
                if signal.exists() and not receipt.exists():
                    if action == "change":
                        choose(frame.model_combo, phone_choice)
                    pending = receipt.with_suffix(".tmp")
                    pending.write_text(frame.model_combo.GetStringSelection(), encoding="utf-8")
                    pending.replace(receipt)

    try:
        completed = _run_with_wx_yield(SimpleNamespace(Yield=yield_to_desktop), [
            flutter, "test", "--no-pub", "--reporter", "expanded",
            rc_test, "--plain-name", "AGY chat information",
            f"--dart-define=NATS_E2E_ENDPOINT=ws://127.0.0.1:{server.config.websocket_port}/nats",
            f"--dart-define=NATS_E2E_TOKEN={token}",
            f"--dart-define=NATS_E2E_WORKSPACE={workspace}",
        ], rc, timeout=160)
        assert completed.returncode == 0, completed.stdout
        owner, = desktop_clear
        chat = frame.chat_store.load_chat(owner)
        assert chat["title"] == "跨端用量验收"
        assert chat["native_title"] == "English native title"
        assert chat["agy_workspace"] == str(workspace)
        assert chat["chat_tool_settings"]["model"] == "claude-fixture"
        assert [turn["question"] for turn in chat["turns"]] == ["首问用量验收"]
        trace = [json.loads(line) for line in (workspace / "acp.jsonl").read_text(encoding="utf-8").splitlines()]
        prompts = [event["params"] for event in trace if event["method"] == "session/prompt"]
        assert len({params["sessionId"] for params in prompts}) == 3
        assert prompts[-1]["sessionId"] == chat["agy_session_id"]
        configured = {(event["params"]["sessionId"], event["params"]["value"])
                      for event in trace if event["method"] == "session/set_config_option"}
        assert all((prompt["sessionId"], "claude-fixture") in configured for prompt in prompts)
    finally:
        (workspace / "release-quota").touch()
        frame._close_agy_clients()
        transport.stop()
        frame._remote_nats_transport = None
        server.stop()
        frame._remote_nats_process = None


def test_codex_pending_settings_over_loopback_nats(frame, wx_app, tmp_path, monkeypatch, wait_for_wx):
    rc = Path(__file__).resolve().parents[2] / "rc"
    flutter = shutil.which("flutter.bat") or shutil.which("flutter")
    if not flutter or not (rc / ".dart_tool" / "package_config.json").is_file():
        pytest.skip("requires the sibling RC test and resolved Flutter packages")

    fixture = Path(__file__).parent / "fixtures" / "codex_settings_app_server.py"
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.delenv("CODEX_HOME", raising=False)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(frame, "_workspace_dir_for_codex", lambda: str(tmp_path))
    monkeypatch.setattr("codex_client.resolve_codex_launch_command",
                        lambda: [sys.executable, "-u", str(fixture), str(tmp_path)])
    monkeypatch.setattr(frame, "_request_codex_chat_information", lambda *_: None)

    route = "codex/gpt-5.3-codex-spark-high"
    busy_route = "codex/gpt-5.4-medium"
    for owner, model, thread, turn in [
        ("cold-codex", route, "cold-thread", "old-cold-turn"),
        ("busy-codex", busy_route, "busy-thread", ""),
    ]:
        chat = {"id": owner, "title": owner, "model": model, "codex_thread_id": thread,
                "codex_turn_id": turn}
        frame.chat_store.upsert_chat(chat)
        if turn:
            frame.chat_store.replace_turns(owner, [{
                "question": f"Prior {owner}", "answer_md": "Done", "request_status": "done", "model": model,
                "codex_thread_id": thread, "codex_turn_id": turn,
            }])
    frame.archived_chats = [frame.chat_store.load_chat(owner) for owner in ("cold-codex", "busy-codex")]

    catalog_requested = threading.Event()

    def read_catalog(_client):
        catalog_requested.set()
        deadline = time.monotonic() + 20
        while not (tmp_path / "release-codex-catalog").exists():
            if time.monotonic() > deadline:
                raise TimeoutError("The phone did not release the fixture directory")
            time.sleep(.02)
        return {
            "models": [
                {"model": "supported", "supportedReasoningEfforts": [{"reasoningEffort": "medium"}],
                 "defaultReasoningEffort": "medium"},
                {"model": "gpt-5.4", "supportedReasoningEfforts": [
                    {"reasoningEffort": "medium"}, {"reasoningEffort": "high"},
                ], "defaultReasoningEffort": "medium"},
            ],
            "modes": [], "default_model": "supported",
        }

    monkeypatch.setattr("mc_frame_tool_settings.CodexAppServerClient.read_tool_settings_catalog", read_catalog)

    runtimes = []
    outcomes = []

    def make_worker(**options):
        worker = CodexWorkerClient(**options)

        class Output:
            def write(self, line):
                message = decode_worker_line(line)
                payload = message.get("payload") or {}
                event = payload.get("event") or {}
                outcomes.append((message["type"], payload.get("chat_id"), payload.get("message"),
                                 event.get("type"), event.get("data")))
                worker._enqueue_worker_message(message)

            def flush(self):
                pass

        runtime = CodexWorkerRuntime(output=Output())
        runtimes.append(runtime)
        monkeypatch.setattr(worker, "start", lambda: None)
        monkeypatch.setattr(worker, "_send_message", runtime.handle_message)
        return worker

    monkeypatch.setattr(main, "CodexWorkerClient", make_worker)
    received = []
    receive = frame._remote_api_message_ui

    def record_message(payload):
        outcome = receive(payload)
        status, body = outcome
        received.append((payload.get("chat_id"), status, body.get("error"), body.get("message")))
        return outcome

    monkeypatch.setattr(frame, "_remote_api_message_ui", record_message)
    token = "codex-settings-test-token"
    monkeypatch.setenv("REMOTE_CONTROL_NATS_PORT", str(_choose_free_port(4632)))
    monkeypatch.setattr(mc_frame_remote_runtime, "DEFAULT_REMOTE_NATS_WEBSOCKET_PORT", _choose_free_port(19180))
    monkeypatch.setattr(frame, "remote_control_pair_id", "default")
    monkeypatch.setattr(frame, "_ensure_cloudflared_origin_bridge", lambda: None)
    frame._start_remote_nats_server_if_configured(token=token, host="127.0.0.1")
    transport = frame._remote_nats_transport
    server = frame._remote_nats_process
    assert transport is not None and server is not None

    def yield_to_desktop():
        wx_app.Yield()
        if (tmp_path / "release-busy-turn").exists():
            # This windowless harness pumps pending wx callbacks. Fire the normal
            # save callbacks so each queue claim sees the durable completed turn.
            frame._flush_chat_state_save()
            frame._flush_codex_background_updates()

    try:
        busy = frame._find_archived_chat("busy-codex")
        assert frame._submit_archived_remote_question(busy, "Prior busy-codex", busy_route, source="terminal")[0]
        wait_for_wx(lambda: busy.get("codex_turn_id") == "busy-running-turn", "the legacy native turn is running")
        assert "tool_settings" not in busy["turns"][0]
        command = [
            flutter, "test", "--no-pub", "--reporter", "expanded",
            "test/agy_parity_loopback_test.dart", "--plain-name", "Codex cold catalog and busy turns",
            f"--dart-define=NATS_E2E_ENDPOINT=ws://127.0.0.1:{server.config.websocket_port}/nats",
            f"--dart-define=NATS_E2E_TOKEN={token}", f"--dart-define=NATS_E2E_WORKSPACE={tmp_path}",
        ]
        completed = _run_with_wx_yield(SimpleNamespace(Yield=yield_to_desktop), command, rc, timeout=90)
        busy_turns = [(turn["question"], turn.get("request_status"), turn.get("request_error"))
                      for turn in busy["turns"]]
        assert completed.returncode == 0, f"{received}\n{busy_turns}\n{outcomes}\n{completed.stdout}"
        assert catalog_requested.is_set()
        trace = [json.loads(line) for line in (tmp_path / "codex-wire.jsonl").read_text(encoding="utf-8").splitlines()]
        cold_argv, = [entry["argv"] for entry in trace if 'model="supported"' in entry.get("argv", [])]
        assert 'model_reasoning_effort="medium"' in cold_argv
        submissions = [(entry["method"], entry["params"]) for entry in trace
                       if entry.get("method") in {"turn/start", "turn/steer"}]
        assert [(method, params["threadId"], params["input"][-1]["text"]) for method, params in submissions] == [
            ("turn/start", "busy-thread", "Prior busy-codex"),
            ("turn/start", "cold-thread", "Codex cold catalog retry"),
            ("turn/steer", "busy-thread", "Codex restored settings"),
            ("turn/start", "busy-thread", "Codex changed settings"),
            ("turn/start", "busy-thread", "Codex FIFO question"),
        ]
        assert submissions[2][1]["expectedTurnId"] == "busy-running-turn"
        assert [params.get("effort") for method, params in submissions if method == "turn/start"] == [
            None, "medium", "high", "medium",
        ]
        cold_turns = frame.chat_store.load_chat("cold-codex")["turns"]
        assert [turn["question"] for turn in cold_turns] == ["Prior cold-codex", "Codex cold catalog retry"]
        assert cold_turns[-1]["codex_thread_id"] == "cold-thread"
        busy_turns = frame.chat_store.load_chat("busy-codex")["turns"]
        assert [turn["request_status"] for turn in busy_turns] == ["done"] * 4
        assert [turn["codex_turn_id"] for turn in busy_turns] == [
            "busy-running-turn", "busy-running-turn", "busy-next-1", "busy-next-2",
        ]
    finally:
        for runtime in runtimes:
            runtime.close()
        transport.stop()
        frame._remote_nats_transport = None
        server.stop()
        frame._remote_nats_process = None
