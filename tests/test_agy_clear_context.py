import sys
import threading

import pytest

from agy_acp import AGY_MODEL_ID, AgyAcpClient
from test_history_ui_automation import _AltAEvent


@pytest.fixture
def agy_project(frame, tmp_path, monkeypatch):
    executable = tmp_path / "agy_acp_fixture.py"
    executable.write_text(
        """
import json
from pathlib import Path
import sys
import uuid

def write(message):
    print(json.dumps(message), flush=True)

for line in sys.stdin:
    message = json.loads(line)
    method = message.get("method")
    params = message.get("params") or {}
    result = {}
    if method == "initialize":
        result = {"protocolVersion": 1}
    elif method in ("session/new", "session/resume"):
        result = {"sessionId": params.get("sessionId") or str(uuid.uuid4()), "configOptions": [
            {"id": "model", "category": "model", "type": "select",
             "currentValue": "gemini-4-neon", "options": [{"value": "gemini-4-neon"}]},
        ]}
    elif method == "session/prompt":
        question = params["prompt"][0]["text"]
        hold_marker = Path.cwd() / "held-prompt"
        if question == "等待中的首问" and not hold_marker.exists():
            hold_marker.touch()
            continue
        write({"jsonrpc": "2.0", "method": "session/update", "params": {
            "sessionId": params["sessionId"], "update": {
                "sessionUpdate": "agent_message_chunk",
                "content": {"type": "text", "text": "reply from " + params["sessionId"]},
            },
        }})
        result = {"stopReason": "end_turn"}
    if "id" in message:
        write({"jsonrpc": "2.0", "id": message["id"], "result": result})
""",
        encoding="utf-8",
    )
    monkeypatch.setenv("MC_AGY_EXECUTABLE", sys._base_executable)
    monkeypatch.setattr(AgyAcpClient, "command", staticmethod(
        lambda _executable: [sys._base_executable, "-u", str(executable)],
    ))
    project = tmp_path / "AGY workspace"
    project.mkdir()
    try:
        yield project
    finally:
        frame._close_agy_clients()


def test_remote_clear_empty_agy_chat_lazily_binds_new_session_on_first_send(
    frame, agy_project, wait_for_wx,
):
    owner = "agy-empty-clear"
    status, created = frame._remote_api_new_chat({
        "chat_id": owner, "model": AGY_MODEL_ID, "agy_workspace": str(agy_project), "title": "项目标题",
    })
    assert status == 200, created
    original = frame.chat_store.load_chat(owner)
    assert original["agy_session_id"]

    status, result = frame._remote_api_clear_context_ui({"chat_id": owner, "request_id": "empty-clear"})
    assert (status, result["accepted"]) == (200, True)
    reset = frame.chat_store.load_chat(owner)
    assert reset["title"] == "项目标题"
    assert reset["agy_workspace"] == str(agy_project)
    assert not reset.get("agy_session_id")
    assert not reset.get("native_identity")
    assert not reset["turns"]
    assert frame.chat_store.get_meta(f"retired-native-history:{original['native_identity']}") == "1"

    status, accepted = frame._remote_api_message_ui({"chat_id": owner, "text": "清除后的首问"})
    assert (status, accepted["accepted"]) == (200, True)
    wait_for_wx(lambda: any("reply from " in row for row in frame.answer_list.GetStrings()), "new AGY answer")
    resumed = frame.chat_store.load_chat(owner)
    assert resumed["agy_session_id"] != original["agy_session_id"]
    assert resumed["native_identity"] != original["native_identity"]
    assert resumed["turns"][0]["answer_md"] == f"reply from {resumed['agy_session_id']}"


def test_clear_replaying_same_agy_question_uses_only_the_new_title_job(
    frame, agy_project, wait_for_wx, monkeypatch,
):
    import main

    old_started = threading.Event()
    old_delivered = threading.Event()
    new_started = threading.Event()
    release_old = threading.Event()
    release_new = threading.Event()
    calls = []

    class TitleProvider:
        def __init__(self, **_):
            pass

        def generate_chat_title(self, question):
            calls.append(question)
            if len(calls) == 1:
                old_started.set()
                release_old.wait(8)
                return "旧会话标题"
            new_started.set()
            release_new.wait(8)
            return "新会话标题"

    monkeypatch.setattr("main.ChatClient", TitleProvider)
    post = main.wx_call_after_if_alive

    def post_with_delivery(callback, *args):
        if args != ("旧会话标题",):
            return post(callback, *args)

        def deliver():
            callback(*args)
            old_delivered.set()

        return post(deliver)

    monkeypatch.setattr(main, "wx_call_after_if_alive", post_with_delivery)
    owner = {"chat_id": "clear-title-job"}
    assert frame._remote_api_new_chat({**owner, "model": AGY_MODEL_ID, "agy_workspace": str(agy_project)})[0] == 200
    try:
        assert frame._remote_api_message_ui({**owner, "text": "等待中的首问"})[0] == 200
        wait_for_wx(lambda: old_started.is_set() and (agy_project / "held-prompt").exists(), "original title and prompt")
        frame._on_char_hook(_AltAEvent(frame.input_edit))
        wait_for_wx(new_started.is_set, "replacement title request after clear")
        release_old.set()
        wait_for_wx(old_delivered.is_set, "stale generator callback")
        assert frame.chat_store.load_chat_summary(owner["chat_id"])["title"] != "旧会话标题"
        release_new.set()
        wait_for_wx(lambda: frame.chat_store.load_chat_summary(owner["chat_id"])["title"] == "新会话标题", "replacement title")
        assert calls == ["等待中的首问", "等待中的首问"]
    finally:
        release_old.set()
        release_new.set()


def test_clear_during_lazy_agy_open_closes_late_client_on_worker(
    frame, agy_project, wait_for_wx, monkeypatch,
):
    owner = {"chat_id": "clear-lazy-opening"}
    assert frame._remote_api_new_chat({**owner, "model": AGY_MODEL_ID, "agy_workspace": str(agy_project),
                                       "title": "项目标题"})[0] == 200
    assert frame._remote_api_clear_context_ui(owner)[0] == 200
    original_open = frame._open_agy_client
    original_close = AgyAcpClient.close
    opened = threading.Event()
    release = threading.Event()
    delayed = []
    closed_by = []

    def open_with_delay(*args, **kwargs):
        client = original_open(*args, **kwargs)
        if not delayed:
            delayed.append(client)
            opened.set()
            release.wait(8)
        return client

    def track_close(client):
        if delayed and client is delayed[0]:
            closed_by.append(threading.current_thread())
        original_close(client)

    monkeypatch.setattr(frame, "_open_agy_client", open_with_delay)
    monkeypatch.setattr(AgyAcpClient, "close", track_close)
    try:
        assert frame._remote_api_message_ui({**owner, "text": "迟到客户端的首问"})[0] == 200
        wait_for_wx(opened.is_set, "lazy ACP client before returning to the worker")
        assert frame._remote_api_clear_context_ui(owner)[0] == 200
        release.set()
        wait_for_wx(lambda: bool(closed_by), "closing the retired client")
        assert all(thread is not threading.main_thread() for thread in closed_by)
    finally:
        release.set()


def test_alt_a_retires_running_agy_and_replays_first_question_with_pending_settings(
    frame, agy_project, wait_for_wx, wait_for_wx_main_loop, monkeypatch,
):
    callbacks = {}
    closed = threading.Event()
    begin = AgyAcpClient.begin_prompt
    cancel = AgyAcpClient.cancel_prompt
    close = AgyAcpClient.close
    cancelled = []

    def watch_prompt(client, question, on_update, on_interaction, *, attachments=()):
        callbacks[client.session_id] = (on_update, on_interaction)
        return begin(client, question, on_update, on_interaction, attachments=attachments)

    def watch_cancel(client, prompt):
        cancelled.append(client.session_id)
        return cancel(client, prompt)

    def watch_close(client):
        close(client)
        if client.session_id in cancelled:
            closed.set()

    monkeypatch.setattr(AgyAcpClient, "begin_prompt", watch_prompt)
    monkeypatch.setattr(AgyAcpClient, "cancel_prompt", watch_cancel)
    monkeypatch.setattr(AgyAcpClient, "close", watch_close)
    owner = "agy-running-clear"
    status, created = frame._remote_api_new_chat({
        "chat_id": owner, "model": AGY_MODEL_ID, "agy_workspace": str(agy_project), "title": "原聊天",
    })
    assert status == 200, created
    original = frame.chat_store.load_chat(owner)
    old_session = original["agy_session_id"]
    selection = {"tool": "agy", "model": "gemini-4-neon"}
    frame._current_chat_state["chat_tool_settings"] = selection
    assert frame._remote_api_message_ui({"chat_id": owner, "text": "等待中的首问"})[0] == 200
    wait_for_wx(lambda: (agy_project / "held-prompt").exists(), "initial native prompt")

    frame._on_char_hook(_AltAEvent(frame.input_edit))
    assert owner in frame._shortcut_clear_pending, frame.GetStatusBar().GetStatusText()
    wait_for_wx(closed.is_set, "old AGY client to cancel and close")

    on_update, on_interaction = callbacks[old_session]
    on_update({"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "OLD LATE ANSWER"}})
    on_interaction("old-request", "session/request_permission", {})
    wait_for_wx_main_loop(lambda: any("reply from " in row for row in frame.answer_list.GetStrings()),
                          "AGY first-question replay")
    resolved = frame.chat_store.load_chat(owner)
    assert cancelled == [old_session]
    assert resolved["title"] == "原聊天"
    assert resolved["agy_workspace"] == str(agy_project)
    assert resolved["chat_tool_settings"] == selection
    assert resolved["agy_session_id"] != old_session
    assert len(resolved["turns"]) == 1
    assert resolved["turns"][0]["question"] == "等待中的首问"
    assert resolved["turns"][0]["answer_md"] == f"reply from {resolved['agy_session_id']}"
    assert not any("OLD LATE ANSWER" in row for row in frame.answer_list.GetStrings())


def test_remote_clear_cold_agy_history_replays_without_switching_desktop_owner(
    frame, agy_project, wait_for_wx,
):
    owner = "agy-archived-clear"
    status, created = frame._remote_api_new_chat({
        "chat_id": owner, "model": AGY_MODEL_ID, "agy_workspace": str(agy_project), "title": "归档项目",
    })
    assert status == 200, created
    original = frame.chat_store.load_chat(owner)
    assert frame._remote_api_message_ui({"chat_id": owner, "text": "归档聊天的首问"})[0] == 200
    wait_for_wx(lambda: any("reply from " in row for row in frame.answer_list.GetStrings()), "original AGY answer")

    other = "other-owner"
    assert frame._remote_api_new_chat_ui({"chat_id": other, "model": "codex/main"})[0] == 200
    frame._load_state()

    status, result = frame._remote_api_clear_context_ui({"chat_id": owner, "request_id": "clear-archived"})
    assert (status, result["accepted"]) == (200, True)
    assert frame.active_chat_id == other

    def replay_finished():
        persisted = frame.chat_store.load_chat(owner)
        return (persisted.get("agy_session_id") not in (None, original["agy_session_id"])
                and persisted["turns"] and persisted["turns"][0].get("request_status") == "done")

    wait_for_wx(replay_finished, "archived AGY first-question replay")
    resumed = frame.chat_store.load_chat(owner)
    assert resumed["title"] == "归档项目"
    assert resumed["agy_workspace"] == str(agy_project)
    assert len(resumed["turns"]) == 1
    assert resumed["turns"][0]["question"] == "归档聊天的首问"
    assert frame.active_chat_id == other
