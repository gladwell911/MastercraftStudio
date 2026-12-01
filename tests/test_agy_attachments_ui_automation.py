import asyncio
import base64
import json
import shutil
import sqlite3
import sys
import time
import threading
from pathlib import Path
from types import SimpleNamespace
from urllib.request import Request, urlopen

import pytest
import wx

import mc_frame_remote_runtime
from agy_acp import AgyAcpClient
from chat_store import ChatStore
from file_transfer import DesktopFileHttpService, DesktopFileLibrary
from remote_nats import RemoteNatsTransport
from remote_nats_protocol import rpc_reply_subject
from test_mobile_desktop_clear_context_e2e import _choose_free_port, _run_with_wx_yield


PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+a+xkAAAAASUVORK5CYII="
)


@pytest.fixture
def agy_attachment_runtime(tmp_path, monkeypatch, frame, request):
    request.addfinalizer(frame._close_agy_clients)
    provider = tmp_path / "attachment_provider.py"
    provider.write_text("""
import json, sys, time, uuid
from pathlib import Path

def update(kind, **facts):
    print(json.dumps({"method": "session/update", "params": {"sessionId": session,
          "update": {"sessionUpdate": kind, **facts}}}), flush=True)

options = [
    {"id": "model", "category": "model", "type": "select", "currentValue": "gemini-4-neon",
     "options": [{"value": "gemini-4-neon", "name": "Neon"}]},
    {"id": "mode", "category": "mode", "type": "select", "currentValue": "auto",
     "options": [{"value": "auto", "name": "Automatic"}, {"value": "plan", "name": "Plan"}]},
]
session = uuid.uuid4().hex
for line in sys.stdin:
    request = json.loads(line)
    method = request["method"]
    request_id = request.get("id")
    params = request.get("params", {})
    if method == "initialize":
        capabilities = {"embeddedContext": True, "image": not Path("disable-image").exists()}
        result = {"protocolVersion": 1, "agentCapabilities": {
            "promptCapabilities": capabilities, "sessionCapabilities": {"resume": {}}}}
    elif method in {"session/new", "session/resume"}:
        session = params.get("sessionId", session)
        result = {"sessionId": session, "configOptions": options}
    elif method == "session/set_config_option":
        option = next(option for option in options if option["id"] == params["configId"])
        option["currentValue"] = params["value"]
        if option["id"] == "mode":
            Path("last-mode").write_text(params["value"], encoding="utf-8")
        result = {"configOptions": options}
    elif method == "session/prompt":
        assert params["sessionId"] == session
        with open("prompts.jsonl", "a", encoding="utf-8") as log:
            log.write(json.dumps(params["prompt"]) + "\\n")
        with open("prompt-times.jsonl", "a", encoding="utf-8") as log:
            log.write(json.dumps(time.monotonic()) + "\\n")
        if params["prompt"][0].get("text") == "execution probe":
            update("agent_thought_chunk", content={"type": "text", "text": "public reasoning fragment"})
            update("plan", entries=[{"content": "继续执行", "status": "in_progress"}])
            update("tool_call", toolCallId="run-a", title="Run command", status="in_progress")
            update("usage_update", used=145, size=2048)
            while not Path("finish-execution").exists():
                time.sleep(0.01)
            for _ in range(30):
                update("tool_call_update", toolCallId="run-a", status="completed",
                       rawOutput={"exit_code": 7, "output": "failure output"},
                       content=[{"type": "content", "content": {"type": "text", "text": "failure output"}}])
                update("usage_update", used=145, size=2048)
            update("tool_call_update", toolCallId="run-a", status="in_progress")
            for key in ("run-b", "run-c"):
                update("tool_call", toolCallId=key, title="Run command", status="completed",
                       rawOutput={"exit_code": 0, "output": "success output"})
            update("tool_call", toolCallId="tool-error", title="Bad argument", status="failed")
            update("tool_call", toolCallId="edit", title="Edit file", status="completed",
                   content=[{"type": "diff", "path": "notes.txt", "oldText": "old\\n", "newText": "new\\n"}])
            for chunk in ("  正文𠀋\\r\\n", "内容🧪\\n" * 2100, "\\r\\nT06_END  "):
                update("agent_message_chunk", content={"type": "text", "text": chunk})
        elif params["prompt"][0].get("text") == "usage authority probe":
            while not Path("emit-authority-probe").exists():
                time.sleep(0.01)
            update("usage_update", used=145, size=2048)
            update("tool_call", toolCallId="first-and-only-tool", title="Authority probe", status="in_progress")
            update("agent_message_chunk", content={"type": "text", "text": "Streaming during the usage read failure"})
            while not Path("finish-authority-probe").exists():
                time.sleep(0.01)
        else:
            update("agent_message_chunk", content={"type": "text", "text": "Received"})
        result = {"stopReason": "end_turn"}
        if params["prompt"][0].get("text") == "execution probe":
            result["usage"] = {"inputTokens": 90, "outputTokens": 21, "cachedReadTokens": 43,
                               "cachedWriteTokens": 0, "thoughtTokens": 9, "totalTokens": 120}
        elif params["prompt"][0].get("text") == "usage second turn":
            result["usage"] = {"cachedReadTokens": 0, "totalTokens": 17}
        elif params["prompt"][0].get("text") == "usage authority probe":
            result["usage"] = {"totalTokens": 120}
    print(json.dumps({"id": request_id, "result": result}), flush=True)
""", encoding="utf-8")
    monkeypatch.setenv("MC_AGY_EXECUTABLE", sys._base_executable)
    monkeypatch.setattr(AgyAcpClient, "command", staticmethod(
        lambda executable: [executable, "-X", "utf8", "-u", str(provider)],
    ))
    monkeypatch.setattr(frame, "_schedule_first_question_auto_title", lambda *args: None)
    monkeypatch.setattr(frame, "_schedule_async_archive_rename", lambda *args: None)
    return tmp_path / "prompts.jsonl"


def test_agy_chat_information_reads_and_reopens_provider_usage(
    frame, tmp_path, wx_app, wait_for_wx, agy_attachment_runtime, monkeypatch,
):
    import mc_frame_chat_information

    monkeypatch.setattr(mc_frame_chat_information, "read_agy_quota", lambda: ("未登录", {}, time.monotonic()))
    status, first = frame._remote_api_new_chat({"model": "agy/main", "agy_workspace": str(tmp_path)})
    assert status == 200, first
    assert frame._switch_current_chat(first["chat_id"])
    publications = []
    monkeypatch.setattr(frame, "_publish_remote_nats_event", publications.append)
    assert frame.answer_list.GetString(0) == "累计暂无"
    frame.input_edit.ChangeValue("execution probe")
    assert frame._on_send_clicked(None)

    def open_information():
        event = wx.CommandEvent(wx.EVT_MENU.typeId, int(frame._chat_information_menu_id))
        frame.ProcessWindowEvent(event)
        wx_app.Yield()
        return frame._chat_information_dialog

    expected = [
        "当前上下文：已用 7.1%（145 / 2048 token）",
        "会话累计 token：120",
        "当前缓存命中：47.8%（43 token）",
        "累计缓存命中：47.8%（43 token）",
    ]
    dialog = open_information()
    wait_for_wx(lambda: dialog.information_list.GetString(0) == expected[0], "live AGY context")
    assert dialog.information_list.GetString(1) == "会话累计 token：暂不可用"
    dialog.Close()
    wx_app.Yield()
    (tmp_path / "finish-execution").touch()
    wait_for_wx(lambda: any(turn.get("request_status") == "done" for turn in frame.active_session_turns),
                "settled AGY turn")
    assert frame.answer_list.GetString(0) == "累计 120"
    assert any(event.get("type") == "chat_session_usage" and event["chat_id"] == first["chat_id"]
               and event["session_usage"]["tokens"] == 120 for event in publications)
    dialog = open_information()
    rows = list(dialog.information_list.GetStrings())
    assert rows[:4] == expected
    assert [row.split("：")[0] for row in rows[4:]] == [
        "Gemini 周限额", "Gemini 5 小时限额", "Claude 和 GPT 共用周限额", "Claude 和 GPT 共用 5 小时限额",
    ]
    dialog.Close()
    wx_app.Yield()
    frame.input_edit.ChangeValue("usage second turn")
    assert frame._on_send_clicked(None)
    wait_for_wx(lambda: len(frame.active_session_turns) == 2
                and frame.active_session_turns[1].get("request_status") == "done", "second settled AGY turn")
    expected[1:] = ["会话累计 token：137", "当前缓存命中：0 token", "累计缓存命中：完整累计暂不可用（已记录 43 token）"]
    frame.active_session_turns.append({"model": "system", "question": "载入文件夹", "request_status": "done"})
    frame._mark_chat_turns_dirty(start_index=2)
    status, second = frame._remote_api_new_chat({"model": "agy/main", "agy_workspace": str(tmp_path)})
    assert status == 200, second
    assert frame._switch_current_chat(second["chat_id"])
    dialog = open_information()
    assert list(dialog.information_list.GetStrings())[:4] == [
        "当前上下文：暂不可用", "会话累计 token：暂不可用",
        "当前缓存命中：暂不可用", "累计缓存命中：暂不可用",
    ]
    dialog.Close()
    wx_app.Yield()
    frame._flush_chat_state_save()
    archived = frame._find_archived_chat(first["chat_id"])
    archived.pop("turns", None)
    started = threading.Event()
    release = threading.Event()
    read_usage = frame.chat_store.load_agy_usage_turns

    def slow_usage_read(chat_id):
        assert threading.current_thread() is not threading.main_thread()
        started.set()
        release.wait(5)
        return read_usage(chat_id)

    monkeypatch.setattr(frame.chat_store, "load_agy_usage_turns", slow_usage_read)
    try:
        publications.clear()
        status, response = frame._remote_api_history_read_ui({"chat_id": first["chat_id"], "limit": 1})
        assert status == 200
        assert len(response["chat"]["turns"]) == 1
        assert started.wait(2)
        assert response["chat"]["session_usage"]["tokens"] is None
        release.set()
        wait_for_wx(lambda: any(event.get("type") == "chat_session_usage"
                               and event["chat_id"] == first["chat_id"]
                               and event["session_usage"]["tokens"] == 137 for event in publications),
                    "exact cumulative total asynchronously from the cold archive")
    finally:
        release.set()
    assert frame._show_history_chat(first["chat_id"])
    dialog = open_information()
    assert list(dialog.information_list.GetStrings())[:4] == expected
    dialog.Close()
    wx_app.Yield()


def test_agy_quota_late_result_cannot_replace_another_source_or_steal_focus(
    frame, tmp_path, wx_app, wait_for_wx, agy_attachment_runtime, monkeypatch,
):
    import mc_frame_chat_information

    source = SimpleNamespace(pair="default")
    monkeypatch.setattr(frame, "_read_pair_id", lambda: source.pair)
    first_started = threading.Event()
    first_ready = threading.Event()
    first_finished = threading.Event()

    def read_quota():
        if not first_started.is_set():
            first_started.set()
            first_ready.wait(5)
            first_finished.set()
            return "", {"Gemini 周限额": ("93%", None)}, time.monotonic()
        return "未登录", {}, time.monotonic()

    monkeypatch.setattr(mc_frame_chat_information, "read_agy_quota", read_quota)
    monkeypatch.setattr(mc_frame_chat_information, "read_agy_quota_account", lambda: "same-login")
    frame.Show()
    status, first = frame._remote_api_new_chat({"model": "agy/main", "agy_workspace": str(tmp_path)})
    assert status == 200, first
    assert frame._show_chat_information()
    first_dialog = frame._chat_information_dialog
    wait_for_wx(first_started.is_set, "starting first account quota")
    first_dialog.Close()
    wx_app.Yield()
    source.pair = "laptop"
    status, second = frame._remote_api_new_chat({"model": "agy/main", "agy_workspace": str(tmp_path)})
    assert status == 200, second
    assert frame._show_chat_information()
    dialog = frame._chat_information_dialog
    dialog.information_list.SetSelection(3)
    wait_for_wx(lambda: "Gemini 周限额：未登录" in dialog.information_list.GetStrings(), "new account status")
    assert dialog.information_list.GetSelection() == 3
    assert wx.Window.FindFocus() == dialog.information_list
    first_ready.set()
    assert first_finished.wait(2)
    wx_app.Yield()
    assert "Gemini 周限额：未登录" in dialog.information_list.GetStrings()
    dialog.Close()
    wx_app.Yield()


def test_agy_quota_timer_keeps_recent_observation_then_shows_expiry_and_refreshes(
    frame, tmp_path, wx_app, wait_for_wx_main_loop, agy_attachment_runtime, monkeypatch,
):
    import agy_information
    import mc_frame_chat_information

    clock = SimpleNamespace(now=100)
    monkeypatch.setattr(agy_information, "time", SimpleNamespace(monotonic=lambda: clock.now))
    first_read = threading.Event()
    refresh_started = threading.Event()
    refresh_ready = threading.Event()

    def read_quota():
        if not first_read.is_set():
            first_read.set()
            return "", {"Gemini 周限额": ("93%", None)}, clock.now
        refresh_started.set()
        refresh_ready.wait(5)
        return "", {"Gemini 周限额": ("94%", None)}, clock.now

    monkeypatch.setattr(mc_frame_chat_information, "read_agy_quota", read_quota)
    monkeypatch.setattr(mc_frame_chat_information, "read_agy_quota_account", lambda: "same-login")
    frame.Show()
    status, created = frame._remote_api_new_chat({"model": "agy/main", "agy_workspace": str(tmp_path)})
    assert status == 200, created
    frame._request_agy_quota(frame._current_chat_state)
    wait_for_wx_main_loop(first_read.is_set, "starting first account quota")
    assert frame._show_chat_information()
    dialog = frame._chat_information_dialog
    rows = dialog.information_list.GetStrings
    try:
        wait_for_wx_main_loop(lambda: "Gemini 周限额：剩余 93%，重置时间暂不可用" in rows(), "first account quota")
        dialog.information_list.SetFocus()
        assert wx.Window.FindFocus() == dialog.information_list
        dialog.information_list.SetSelection(5)
        previous = list(rows())
        dialog.refresh_timer.StartOnce(20)
        wait_for_wx_main_loop(lambda: not dialog.refresh_timer.IsRunning(), "fresh cache check")
        assert not refresh_started.is_set()
        assert list(rows()) == previous
        clock.now += 60
        dialog.refresh_timer.StartOnce(20)
        wait_for_wx_main_loop(refresh_started.is_set, "periodic AGY quota query")
        assert "Gemini 周限额：已过期" in rows()
        assert dialog.information_list.GetSelection() == 5
        assert wx.Window.FindFocus() == dialog.information_list
        refresh_ready.set()
        wait_for_wx_main_loop(lambda: "Gemini 周限额：剩余 94%，重置时间暂不可用" in rows(), "refreshed account quota")
        assert dialog.information_list.GetSelection() == 5
        assert wx.Window.FindFocus() == dialog.information_list
    finally:
        refresh_ready.set()
        dialog.Close()
        wx_app.Yield()


@pytest.mark.parametrize("supports_image", [True, False])
def test_agy_desktop_file_picker_preserves_input_on_missing_capability(
    frame, tmp_path, monkeypatch, wait_for_wx, supports_image, agy_attachment_runtime,
):
    if not supports_image:
        (tmp_path / "disable-image").touch()
    image = tmp_path / "picture.png"
    image.write_bytes(PNG)
    document = tmp_path / "原文 #%.txt"
    document.write_bytes("蓝图𠀋\r\nAGY_RESOURCE_1A47".encode("utf-8"))
    status, chat = frame._remote_api_new_chat({"model": "agy/main", "agy_workspace": str(tmp_path)})
    assert status == 200, chat
    assert frame._switch_current_chat(chat["chat_id"])

    class PickedFiles:
        def ShowModal(self):
            return wx.ID_OK

        def GetPaths(self):
            return [str(image), str(document)]

        def Destroy(self):
            pass

    monkeypatch.setattr(wx, "FileDialog", lambda *args, **kwargs: PickedFiles())
    messages = []
    monkeypatch.setattr(wx, "MessageBox", lambda text, *_args: messages.append(text))
    frame.input_edit.ChangeValue("已输入的正文")
    frame._load_chat_attachments_via_dialog()
    if not supports_image:
        wait_for_wx(lambda: bool(messages), "capability message")
        assert "图片" in messages[-1] and "picture.png" in messages[-1]
        assert frame.input_edit.GetValue() == "已输入的正文"
        assert [attachment["name"] for attachment in frame._pending_input_attachments] == [image.name, document.name]
        assert frame.active_session_turns == []
        assert not agy_attachment_runtime.exists()
        return

    wait_for_wx(lambda: any(turn.get("request_status") == "done" for turn in frame.active_session_turns),
                "native attachment response")
    assert len(frame.active_session_turns) == 1
    assert not messages
    blocks = json.loads(agy_attachment_runtime.read_text(encoding="utf-8"))
    assert blocks == [
        {"type": "text", "text": "已输入的正文"},
        {"type": "image", "mimeType": "image/png", "data": base64.b64encode(PNG).decode("ascii")},
        {"type": "resource", "resource": {
            "uri": document.as_uri(), "mimeType": "text/plain", "text": "蓝图𠀋\r\nAGY_RESOURCE_1A47",
        }},
    ]


@pytest.mark.parametrize("queue_after_settings_change", [False, True])
@pytest.mark.parametrize("instruction", ["Read both attachments", ""])
def test_agy_rc_attachment_confirmation_and_message_retry_submit_once(
    frame, tmp_path, wait_for_wx, wait_for_wx_main_loop, agy_attachment_runtime,
    queue_after_settings_change, instruction, monkeypatch,
):
    status, chat = frame._remote_api_new_chat({"model": "agy/main", "agy_workspace": str(tmp_path)})
    assert status == 200, chat
    owner = chat["chat_id"]
    milestones = {}
    claim = frame.chat_store.claim_agy_queued_turn
    commit = frame.chat_store.commit_agy_terminal
    done = frame._on_done
    launch = frame._launch_next_agy_tool_turn
    deliver = frame._deliver_agy_events

    def record_delivery(chat_id, run, batch):
        started = time.monotonic()
        deliver(chat_id, run, batch)
        milestones.setdefault("wx deliveries", []).append((len(batch), started, time.monotonic()))

    def record_done(index, *args, **kwargs):
        milestones[f"wx {index} started"] = time.monotonic()
        done(index, *args, **kwargs)
        milestones[f"wx {index} done"] = time.monotonic()

    def record_launch(chat_id):
        milestones.setdefault("launch attempts", []).append((
            time.monotonic(), chat_id in frame._agy_busy, frame._chat_turn_dirty_from.get(chat_id),
        ))
        launch(chat_id)

    def record_claim(chat_id, index, *args):
        milestones["claim started"] = time.monotonic()
        claimed = claim(chat_id, index, *args)
        if claimed:
            milestones["claimed"] = time.monotonic()
        return claimed

    def record_commit(chat_id, index, *args):
        milestones[f"commit {index} started"] = time.monotonic()
        committed = commit(chat_id, index, *args)
        if committed:
            milestones[f"committed {index}"] = time.monotonic()
        return committed

    monkeypatch.setattr(frame.chat_store, "claim_agy_queued_turn", record_claim)
    monkeypatch.setattr(frame.chat_store, "commit_agy_terminal", record_commit)
    monkeypatch.setattr(frame, "_on_done", record_done)
    monkeypatch.setattr(frame, "_launch_next_agy_tool_turn", record_launch)
    monkeypatch.setattr(frame, "_deliver_agy_events", record_delivery)
    frame.file_library = DesktopFileLibrary(tmp_path / "attachments")
    frame.file_service = http_service = DesktopFileHttpService(frame.file_library)
    transport = RemoteNatsTransport(
        pair_id="default", token="test-token", durable_store=frame.chat_store,
        chat_attachment_support=True, on_file_command=frame._remote_api_file_command_ui,
        on_message=frame._remote_api_message,
    )
    responses = []

    class Connection:
        async def publish(self, subject, data):
            responses.append((subject, json.loads(data)))

    transport._nats_client = Connection()
    sequence = 0
    epoch = ""

    def rpc(kind, **fields):
        nonlocal sequence
        sequence += 1
        request = f"request-{sequence}"
        subject = rpc_reply_subject("default", "phone", "phone-session", request)
        envelope = {
            "id": request, "type": kind, "device_id": "phone", "created_at": 123,
            "session_id": "phone-session", "reply_subject": subject,
            **fields,
        }
        if kind != "hello":
            envelope.update(protocol_version=2, chat_id=owner, request_id=request, epoch=epoch, body=fields)
        message = SimpleNamespace(data=json.dumps(envelope).encode())
        worker = threading.Thread(target=lambda: asyncio.run(transport._handle_rpc_message(message)))
        worker.start()
        wait_for_wx(lambda: not worker.is_alive(), f"remote {kind} response")
        worker.join()
        reply_subject, reply = responses.pop()
        assert reply_subject == subject
        return reply["status"], reply["body"]

    status, hello = rpc("hello", protocol_versions=[2])
    assert status == 200
    epoch = hello["epoch"]
    http_service.start()
    try:
        if queue_after_settings_change:
            assert rpc("message", text="execution probe")[0] == 200
            wait_for_wx(agy_attachment_runtime.is_file, "running AGY prompt")
            status, settings = frame._remote_api_tool_settings_get_ui({"chat_id": owner})
            assert (status, settings["settings"]["mode"]) == (200, "auto")
            status, settings = frame._remote_api_tool_settings_set_ui({
                "chat_id": owner, "settings": {"mode": "plan"},
            })
            assert (status, settings["settings"]["mode"]) == (200, "plan")
        file_ids = []
        for ordinal, (name, data) in enumerate((("picture.png", PNG), ("note.txt", b"RC_RESOURCE_58E9"))):
            status, upload = rpc(
                "file_upload_request", name=name, size_bytes=len(data),
                attachment_send_id="draft", attachment_upload_id=f"draft-{ordinal}",
            )
            assert status == 200, upload
            with urlopen(Request(upload["upload_url"], data=data, method="PUT")) as transfer:
                assert transfer.status == 201
            complete = {"file_id": upload["file_id"], "size_bytes": len(data), "attachment_send_id": "draft"}
            assert rpc("file_complete", **complete)[0] == 200
            assert rpc("file_complete", **complete)[0] == 200
            file_ids.append(upload["file_id"])

        request = {"text": instruction, "client_send_id": "draft", "attachment_file_ids": file_ids}
        status, reply = rpc("message", **request)
        assert status == 200, reply
        assert rpc("message", **request)[0] == 200
        if queue_after_settings_change:
            assert len(agy_attachment_runtime.read_text(encoding="utf-8").splitlines()) == 1
            assert not (tmp_path / "last-mode").exists()
            assert frame._remote_api_tool_settings_set_ui({
                "chat_id": owner, "settings": {"mode": "auto"},
            })[0] == 200
            queued = frame.chat_store.load_turns(owner)[-1]
            assert queued["request_status"] == "queued"
            assert queued["tool_settings"]["mode"] == "plan"
            assert queued["client_send_id"] == "draft"
            milestones["predecessor released"] = time.monotonic()
            (tmp_path / "finish-execution").touch()
        expected_count = 2 if queue_after_settings_change else 1
        prompt_times = tmp_path / "prompt-times.jsonl"

        def projected():
            if "ACP received" not in milestones and prompt_times.is_file():
                times = prompt_times.read_text(encoding="utf-8").splitlines()
                if len(times) == expected_count:
                    milestones["ACP received"] = float(times[-1])
            if (frame._chat_target_for_request(owner)[1][-1]["request_status"] == "done"
                    and any(row[:3] == ("answer", expected_count - 1, "Received") for row in frame.answer_meta)):
                milestones.setdefault("wx projected", time.monotonic())
                return True
            return False

        try:
            wait_for_wx_main_loop(projected, "wx attachment reply projection")
        except AssertionError as error:
            raise AssertionError(f"{error}. Milestones: {milestones}") from error
        assert (milestones["ACP received"] <= milestones[f"committed {expected_count - 1}"]
                <= milestones["wx projected"])
        if queue_after_settings_change:
            assert milestones["committed 0"] <= milestones["claimed"] <= milestones["ACP received"]
        final_turn = frame.chat_store.load_turns(owner)[-1]
        assert final_turn["request_status"] == "done" and final_turn["answer_md"] == "Received"
        assert [Path(item["path"]).read_bytes() for item in final_turn["attachments"]] == [
            PNG, b"RC_RESOURCE_58E9",
        ]
        assert frame._chat_target_for_request(owner)[1][-1]["answer_md"] == "Received"
        assert frame.chat_store.count_turns(owner) == expected_count
        lines = agy_attachment_runtime.read_text(encoding="utf-8").splitlines()
        assert len(lines) == expected_count
        if queue_after_settings_change:
            assert (tmp_path / "last-mode").read_text(encoding="utf-8") == "plan"
        blocks = json.loads(lines[-1])
        if instruction:
            assert blocks.pop(0) == {"type": "text", "text": instruction}
        image, resource = blocks
        assert image["type"] == "image" and base64.b64decode(image["data"]) == PNG
        assert resource["type"] == "resource" and resource["resource"]["text"] == "RC_RESOURCE_58E9"
    finally:
        http_service.stop()


def test_agy_usage_authority_read_failure_preserves_streaming_answer_and_tool_step(
    frame, tmp_path, wait_for_wx, agy_attachment_runtime, monkeypatch, capsys,
):
    status, chat = frame._remote_api_new_chat({"model": "agy/main", "agy_workspace": str(tmp_path)})
    assert status == 200, chat
    owner = chat["chat_id"]
    publications = []
    monkeypatch.setattr(frame, "_publish_remote_nats_event", publications.append)
    frame.input_edit.ChangeValue("usage authority probe")
    assert frame._on_send_clicked(None)

    original = frame.chat_store.get_clear_reconciliation_authority
    fault_reads = []

    def fault(chat_id):
        if chat_id == owner:
            fault_reads.append(chat_id)
            raise sqlite3.OperationalError("temporary authority read failure")
        return original(chat_id)

    def visible_tool():
        frame._flush_chat_state_save()
        status, body = frame._remote_api_execution_page_ui({"chat_id": owner}, secret="usage-authority-test")
        return status == 200 and any(row["list_text"] == "执行中：Authority probe" for row in body["rows"])

    with monkeypatch.context() as failing:
        failing.setattr(frame.chat_store, "get_clear_reconciliation_authority", fault)
        (tmp_path / "emit-authority-probe").touch()
        wait_for_wx(visible_tool, "tool step delivered while usage authorization is unavailable")
        wait_for_wx(lambda: any("Streaming during the usage read failure" in row
                               for row in frame.answer_list.GetStrings()), "streaming answer delivered")
        assert fault_reads
        assert not any(event.get("type") == "chat_session_usage" for event in publications)
        assert "temporary authority read failure" not in capsys.readouterr().err

    (tmp_path / "finish-authority-probe").touch()
    wait_for_wx(lambda: any(event.get("type") == "chat_session_usage" and event["chat_id"] == owner
                           and event["session_usage"]["tokens"] == 120 for event in publications),
                "later authorized usage publication")
    assert frame.answer_list.GetString(0) == "累计 120"
    assert visible_tool()


def test_agy_native_process_rows_and_paged_literal_answer(
    frame, tmp_path, wait_for_wx, agy_attachment_runtime,
):
    frame._chat_store_enabled = True
    status, chat = frame._remote_api_new_chat({"model": "agy/main", "agy_workspace": str(tmp_path)})
    assert status == 200, chat
    owner = chat["chat_id"]
    frame.input_edit.ChangeValue("execution probe")
    assert frame._on_send_clicked(None)

    def page():
        frame._flush_chat_state_save()
        status, body = frame._remote_api_execution_page_ui({"chat_id": owner}, secret="t06-private")
        assert status == 200 or body.get("error") == "EXECUTION_SOURCE_PENDING", body
        return body.get("rows", [])

    def command_row():
        return next((row for row in page() if "执行中：Run command" == row["list_text"]), None)

    wait_for_wx(command_row, "in-progress tool row")
    before = command_row()["row_id"]
    (tmp_path / "finish-execution").touch()
    wait_for_wx(lambda: frame.active_session_turns[0].get("request_status") == "done", "literal answer")
    frame._flush_chat_state_save()
    wait_for_wx(lambda: any(row.get("kind") == "final" for row in page()), "persisted execution page")
    rows = page()
    first = next(row for row in rows if row["row_id"] == before)
    assert first["list_text"] == "已完成（退出码 7）：Run command"
    assert first["detail_text"].count("failure output") == 1
    successes = [row for row in rows if row["list_text"] == "已完成：Run command"]
    assert len({row["row_id"] for row in successes}) == 2
    assert all("success output" in row["detail_text"] for row in successes)
    assert any(row["list_text"] == "失败：Bad argument" for row in rows)
    assert any("-old\n+new" in row["detail_text"] for row in rows)
    assert any(row["detail_text"] == "public reasoning fragment" for row in rows)
    assert any(row["list_text"] == "AGY 计划" and "继续执行" in row["detail_text"] for row in rows)
    used = [row for row in rows if row["list_text"] == "AGY 上下文用量：145 / 2048 tokens"]
    assert len(used) == 1

    answer = next(row for row in rows if row.get("kind") == "final")
    reopened = ChatStore(frame.chat_store.db_path)
    reopened.initialize()
    transport = RemoteNatsTransport(pair_id="default", token="t06-private", durable_store=reopened)
    cursor = answer["answer_text_continuation"]
    assert cursor
    full = answer["answer_text"]
    while cursor:
        status, piece = transport._route_command({"type": "content_page", "chat_id": owner, "body": {"cursor": cursor}})
        assert status == 200, piece
        full += piece["text"]
        cursor = piece["cursor"]
    expected = "  正文𠀋\r\n" + "内容🧪\n" * 2100 + "\r\nT06_END  "
    assert full == expected
    assert reopened.load_chat(owner)["turns"][0]["answer_md"] == expected


def test_rc_share_and_library_failures_over_loopback_nats(
        frame, wx_app, tmp_path, monkeypatch, agy_attachment_runtime):
    rc = Path(__file__).resolve().parents[2] / "rc"
    flutter = shutil.which("flutter.bat") or shutil.which("flutter")
    if not flutter or not (rc / ".dart_tool" / "package_config.json").is_file():
        pytest.skip("requires the sibling RC worktree and resolved Flutter packages")

    monkeypatch.setattr(frame, "_schedule_first_question_auto_title", lambda *_: None)
    status, other = frame._remote_api_new_chat({"model": "codex/main", "title": "Other chat"})
    assert status == 200, other
    status, target = frame._remote_api_new_chat({
        "model": "agy/main", "agy_workspace": str(tmp_path), "title": "Attachment target",
    })
    assert status == 200, target
    owner = target["chat_id"]
    frame.file_library = DesktopFileLibrary(tmp_path / "mc-files")
    frame.file_service = files = DesktopFileHttpService(frame.file_library)
    assert files.start()
    token = "synthetic-attachment-loopback"
    tcp = _choose_free_port(4693)
    ws = _choose_free_port(19206)
    dead_http = _choose_free_port(19305)
    monkeypatch.setenv("REMOTE_CONTROL_NATS_PORT", str(tcp))
    monkeypatch.setattr(mc_frame_remote_runtime, "DEFAULT_REMOTE_NATS_WEBSOCKET_PORT", ws)
    monkeypatch.setattr(frame, "remote_control_pair_id", "default")
    monkeypatch.setattr(frame, "_ensure_cloudflared_origin_bridge", lambda: None)
    frame._start_remote_nats_server_if_configured(token=token, host="127.0.0.1")
    transport = frame._remote_nats_transport
    server = frame._remote_nats_process
    try:
        assert transport is not None and server is not None
        names = {}
        evidence = set()
        library_only = "library-only-long-file-name-for-scaled-keyboard-error-and-retry.txt"
        original_file = transport.on_file_command

        def file_command(payload):
            body = frame._file_command_body(payload)
            send_id = body.get("attachment_send_id")
            if not send_id:
                return original_file(payload)
            command = payload["type"]
            if command == "file_upload_request":
                name = body["name"]
                names[send_id] = name
                if name == "share-only.txt" and name not in evidence:
                    evidence.add(name)
                    return 503, {"accepted": False, "error": "attachment_upload_unavailable"}
                status, response = original_file(payload)
                if name == "share-with.txt" and name not in evidence and status == 200:
                    evidence.add(name)
                    response["upload_url"] = f"http://127.0.0.1:{dead_http}/failure"
                return status, response
            name = names.get(send_id)
            if command == "file_complete" and name == library_only and name not in evidence:
                evidence.add(name)
                return 503, {"accepted": False, "error": "attachment_reference_unavailable"}
            return original_file(payload)

        original_publish = transport._publish_response

        async def publish(event, subject):
            body = event.get("body") or {}
            name = names.get(body.get("client_send_id"))
            if body.get("accepted") is True and name == "library-with.txt" and name not in evidence:
                evidence.add(name)
                return
            await original_publish(event, subject)

        monkeypatch.setattr(transport, "on_file_command", file_command)
        monkeypatch.setattr(transport, "_publish_response", publish)
        completed = _run_with_wx_yield(wx_app, [
            flutter, "test", "--no-pub", "--reporter=expanded",
            "test/agy_parity_loopback_test.dart", "--plain-name", "RC system share and library send",
            f"--dart-define=NATS_E2E_ENDPOINT=ws://127.0.0.1:{server.config.websocket_port}/nats",
            f"--dart-define=NATS_E2E_TOKEN={token}",
            f"--dart-define=NATS_E2E_WORKSPACE={tmp_path}",
            f"--dart-define=NATS_ATTACHMENT_TARGET={owner}",
        ], rc, timeout=95)
        assert completed.returncode == 0, completed.stdout
        expected = {
            "share-only.txt": "", "share-with.txt": "Share instruction",
            library_only: "", "library-with.txt": "Library instruction",
        }
        assert evidence == expected.keys()
        assert len(names) == 4
        turns = frame.chat_store.load_turns(owner)
        assert len(turns) == 4
        assert frame.chat_store.count_turns(other["chat_id"]) == 0
        calls = [json.loads(line) for line in agy_attachment_runtime.read_text(encoding="utf-8").splitlines()]
        assert len(calls) == 4
        for (filename, instruction), turn, blocks in zip(expected.items(), turns, calls):
            assert turn["question"] == instruction
            attachment, = turn["attachments"]
            assert Path(attachment["path"]).read_text(encoding="utf-8") == f"TAIL:{filename}"
            if instruction:
                assert blocks.pop(0) == {"type": "text", "text": instruction}
            block, = blocks
            assert block["type"] == "resource"
            assert block["resource"]["text"] == f"TAIL:{filename}"
    finally:
        files.stop()
        frame._close_agy_clients()
        if transport is not None:
            transport.stop()
            frame._remote_nats_transport = None
        if server is not None:
            server.stop()
            frame._remote_nats_process = None
