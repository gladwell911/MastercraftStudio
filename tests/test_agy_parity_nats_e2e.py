"""Drive the RC widget and the MC frame through a loopback NATS server."""

from datetime import datetime, timedelta
import json
from pathlib import Path
import shutil
import sys
import time
from types import SimpleNamespace

import pytest

import agy_information
import main
import mc_frame_remote_runtime
from agy_acp import AgyAcpClient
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
            rc_test,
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
