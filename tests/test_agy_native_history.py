import json
import sys
from types import SimpleNamespace

import pytest
import wx

import main
from chat_client import ChatClient

from agy_acp import AgyAcpClient
from agy_history import _AgyReplay
from chat_store import ChatStore
from native_history import NativeSessionIdentity, NativeSessionSnapshot


def test_replay_attaches_followup_identity_and_final_to_same_native_round():
    replay = _AgyReplay("session")
    for kind, message, content, phase in [
        ("user_message_chunk", "original", "首问", ""),
        ("agent_message_chunk", "progress", "进行中", "commentary"),
        ("user_message_chunk", "followup", "好的，", ""),
        ("user_message_chunk", "followup", "继续", ""),
        ("agent_message_chunk", "final", "最终正文", ""),
    ]:
        replay.update({"sessionUpdate": kind, "turnId": "round", "messageId": message,
                       "phase": phase, "content": {"type": "text", "text": content}})
    (original, followup), _ = replay.completed_history()
    assert original["question"] == "首问"
    assert original["answer_md"] == "最终正文" and original["provider_message_id"] == "final"
    assert followup["question"] == "好的，继续"
    assert followup["provider_user_message_id"] == "followup"
    assert original["question_order"] < followup["question_order"] < original["answer_order"]
    assert "created_at" not in original and "answer_at" not in original
    assert followup["agy_followup_parent"] == "round" and not followup.get("answer_md")
    assert ChatStore._native_turn_matches({"question": "好的，继续", "provider_user_message_id": "followup"}, followup)


def test_replay_retains_final_tail_and_only_excludes_identifiable_commentary():
    replay = _AgyReplay("session")
    for identity, phase, text in [
        ("progress", "commentary", "过程首片"),
        ("progress", "", "过程尾片"),
        (None, "", "保留身份不明的原文。"),
        ("answer", "final", "最终首片"),
        ("answer", "", "和尾片"),
        ("afterthought", "commentary", "附带过程"),
    ]:
        replay.update({"sessionUpdate": "agent_message_chunk", "messageId": identity,
                       "phase": phase, "content": {"type": "text", "text": text}})
    (turn,), _ = replay.completed_history()
    assert turn["answer_md"] == "保留身份不明的原文。最终首片和尾片"
    assert turn["provider_message_id"] == "answer"


@pytest.mark.parametrize(("chunks", "answer", "identity", "position"), [
    ([("m", "commentary", "过程"), ("m", "", "正文"), ("m", "", "尾片")],
     "正文尾片", "m", 3),
    ([("m", "commentary", "过程"), ("m", "", "正文"), (None, "", "尾片")],
     "正文尾片", "m", 3),
    ([("progress", "", "过程首片"), ("progress", "commentary", "过程尾片"),
      ("answer", "final", "正文")], "正文", "answer", 3),
    ([("m", "commentary", "过程")], "", "", 0),
])
def test_replay_resolves_agent_message_phases_at_settlement(chunks, answer, identity, position):
    replay = _AgyReplay("session")
    for index, (message_id, phase, text) in enumerate(chunks, start=1):
        replay.update({
            "sessionUpdate": "agent_message_chunk", "messageId": message_id,
            "phase": phase, "content": {"type": "text", "text": text},
            "timestamp": 100 + index,
        })
    turns, _ = replay.completed_history()
    if not answer:
        assert not turns
        return
    turn, = turns
    assert turn["answer_md"] == answer
    assert turn["provider_message_id"] == identity
    assert turn["answer_order"] == (100 + position) * 1_000_000_000
    assert turn["answer_at"] == 100 + position


FAKE_AGY = r"""
import json, os, sys
from pathlib import Path

def write(payload):
    print(json.dumps({"jsonrpc": "2.0", **payload}), flush=True)

def update(session, update_kind, **fields):
    write({"method": "session/update", "params": {"sessionId": session,
           "update": {"sessionUpdate": update_kind, **fields}}})

for line in sys.stdin:
    request = json.loads(line)
    method = request["method"]
    params = request["params"]
    with open(os.environ["AGY_TRACE"], "a", encoding="utf-8") as stream:
        stream.write(json.dumps({**request, 'fixturePid': os.getpid()}) + '\n')
    source = json.loads(Path(os.environ["AGY_SOURCE"]).read_text(encoding="utf-8"))
    session = params.get("sessionId", "app-session")
    if method == "initialize":
        result = {"protocolVersion": 1, "agentCapabilities": {"loadSession": True,
                  "sessionCapabilities": {"list": {}, "resume": {}}},
                  "_meta": {"accountId": "fixture-account", "storageId": "fixture-store"}}
    elif method == "session/list":
        if not params.get("cursor"):
            result = {"sessions": [], "nextCursor": "second-page"}
        else:
            result = {"sessions": [source["session"]]}
    elif method == "session/load":
        assert params["cwd"] == source.get("expected_cwd", source["session"]["cwd"])
        for index, pair in enumerate(source["turns"]):
            update(session, "user_message_chunk", messageId=f"u{index}",
                   content={"type": "text", "text": pair[0]})
            update(session, "tool_call", toolCallId=f"tool{index}", title="read fixture",
                   kind="read", status="in_progress")
            update(session, "tool_call_update", toolCallId=f"tool{index}", status="completed",
                   rawOutput="fixture output")
            update(session, "agent_message_chunk", messageId=f"a{index}",
                   content={"type": "text", "text": pair[1]})
        result = {"sessionId": session}
    elif method == "session/prompt":
        assert session == source["session"]["sessionId"]
        update(session, "session_info_update", title="AGY title from live event")
        update(session, "agent_message_chunk", content={"type": "text", "text": "same native context"})
        result = {"stopReason": "end_turn"}
    elif method == "session/new":
        result = {"sessionId": session, "configOptions": [{"id": "model", "category": "model",
            "name": "Model", "type": "select", "currentValue": "gemini-4-neon",
            "options": [{"value": "gemini-4-neon", "name": "Gemini 4 Neon"}]}]}
    else:
        result = {"sessionId": session}
    write({"id": request["id"], "result": result})
"""


def _save_mc_agy_owner(frame, session_id, workspace):
    identity = SimpleNamespace(initialization={"_meta": {"accountId": "fixture-account"}})
    frame.chat_store.upsert_chat({
        "id": f"mc-{session_id}", "model": "agy/main",
        "agy_session_id": session_id, "agy_workspace": str(workspace),
        "agy_native_owner": AgyAcpClient.native_owner(identity, "default"),
    })


@pytest.fixture(autouse=True)
def disable_live_title_requests(monkeypatch):
    monkeypatch.setattr(ChatClient, "generate_chat_title", lambda *_: "")


@pytest.mark.parametrize("source,question,expected", [
    ("remote", "How do I restore this project?", "项目恢复方法"),
    ("desktop", "How do I restore this project?", "项目恢复方法"),
    ("desktop", r'cd /d "C:\code\测试项目"', "测试项目"),
])
def test_first_agy_question_uses_the_chinese_title_service(frame, tmp_path, monkeypatch, wait_for_wx,
                                                          source, question, expected):
    from test_chat_tool_settings_ui_automation import choose, send

    script = tmp_path / "agy_fixture.py"
    script.write_text(FAKE_AGY, encoding="utf-8")
    fixture = tmp_path / "source.json"
    fixture.write_text(json.dumps({
        "session": {"sessionId": "app-session", "cwd": str(tmp_path)}, "turns": [],
    }), encoding="utf-8")
    monkeypatch.setenv("AGY_TRACE", str(tmp_path / "trace.jsonl"))
    monkeypatch.setenv("AGY_SOURCE", str(fixture))
    monkeypatch.setenv("MC_AGY_EXECUTABLE", sys._base_executable)
    monkeypatch.setattr(AgyAcpClient, "command", staticmethod(
        lambda executable: [executable, "-u", str(script)]))
    title_prompts = []

    class TitleClient:
        def __init__(self, *, api_key, model, timeout):
            assert model == "doubao-2.0-mini"

        def generate_chat_title(self, prompt):
            title_prompts.append(prompt)
            return "项目恢复方法"

    monkeypatch.setattr(main, "ChatClient", TitleClient)
    monkeypatch.setattr(main, "openrouter_api_key_for_app", lambda: "fixture")
    if source == "remote":
        status, created = frame._remote_api_new_chat({"model": "agy/main", "agy_workspace": str(tmp_path)})
        assert status == 200, created
        chat_id = created["chat_id"]
        status, accepted = frame._remote_api_message_ui({"chat_id": chat_id, "text": question, "model": "agy/main"})
        assert status == 200, accepted
    else:
        monkeypatch.setattr(frame, "_workspace_dir_for_codex", lambda: str(tmp_path))
        monkeypatch.setattr(wx, "MessageBox", lambda message, *_args, **_kwargs: pytest.fail(message))
        choose(frame.tool_combo, "AGY")
        before = frame.active_chat_id
        click = wx.CommandEvent(wx.wxEVT_BUTTON, frame.new_chat_button.GetId())
        click.SetEventObject(frame.new_chat_button)
        frame.new_chat_button.GetEventHandler().ProcessEvent(click)
        wait_for_wx(lambda: frame.active_chat_id != before, "new desktop AGY chat")
        chat_id = frame.active_chat_id
        send(frame, question)
    wait_for_wx(lambda: frame._remote_api_state_ui({"chat_id": chat_id})[1]["turns"][0]["answer"]
                == "same native context", "first AGY reply")
    def history():
        return frame._remote_api_history_read_ui({"chat_id": chat_id})[1]["chat"]

    wait_for_wx(lambda: history()["title"] == expected, "AGY display title")
    assert title_prompts == ([] if question.startswith("cd ") else [question])
    assert history()["title_source"] == "auto"
    assert history()["agy_native_title"] == "AGY title from live event"

    def select_rename(menu):
        items = {item.GetItemLabelText(): item for item in menu.GetMenuItems()}
        assert "查看 AGY 原生标题" not in items
        menu.ProcessEvent(wx.CommandEvent(wx.EVT_MENU.typeId, items["重命名聊天"].GetId()))

    class RenameDialog:
        def __init__(self, _parent, title):
            assert title == expected

        def ShowModal(self):
            return wx.ID_OK

        def get_value(self):
            return "My manual title"

        def Destroy(self):
            pass

    monkeypatch.setattr(frame, "PopupMenu", select_rename)
    monkeypatch.setattr(main, "RenameDialog", RenameDialog)
    frame._show_history_menu(chat_id)
    assert (history()["title"], history()["title_source"]) == ("My manual title", "manual")


@pytest.mark.parametrize("provider_drive_path", [
    False,
    pytest.param(True, marks=pytest.mark.skipif(sys.platform != "win32", reason="Windows AGY path")),
])
def test_discovers_replays_and_resumes_native_history(
        frame, tmp_path, monkeypatch, wait_for_wx, provider_drive_path):
    script = tmp_path / "agy_fixture.py"
    script.write_text(FAKE_AGY, encoding="utf-8")
    trace = tmp_path / "trace.jsonl"
    fixture = tmp_path / "source.json"
    project = tmp_path / "native project"
    project.mkdir()
    fixture.write_text(json.dumps({
        "expected_cwd": str(project),
        "session": {"sessionId": "terminal-id",
                    "cwd": "/" + project.as_posix() if provider_drive_path else str(project),
                    "title": "English from AGY history",
                    "updatedAt": "2026-11-26T06:00:00Z"},
        "turns": [["同文问题", "完整正文和尾标"], ["同文问题", "完整正文和尾标"]],
    }), encoding="utf-8")
    monkeypatch.setenv("AGY_TRACE", str(trace))
    monkeypatch.setenv("AGY_SOURCE", str(fixture))
    monkeypatch.setenv("MC_AGY_EXECUTABLE", sys._base_executable)
    monkeypatch.setattr(AgyAcpClient, "command", staticmethod(
        lambda executable: [executable, "-u", str(script)]))
    _save_mc_agy_owner(frame, "terminal-id", project)
    chat_id = "mc-terminal-id"
    stale = frame.chat_store.load_chat_summary(chat_id)
    stale.update(title="English from an earlier AGY version", title_source="native")
    frame.chat_store.upsert_chat(stale)
    title_prompts = []

    class TitleClient:
        def __init__(self, **_):
            pass

        def generate_chat_title(self, question):
            title_prompts.append(question)
            return "重复提问记录"

    monkeypatch.setattr(main, "ChatClient", TitleClient)
    monkeypatch.setattr(main, "openrouter_api_key_for_app", lambda: "fixture")

    frame.chat_store.notification_sync(pair_id="default", device_id="private-device",
                                       baseline=0, incarnation="test", secret="test")

    def listed():
        return [row for row in frame._remote_api_history_list_ui()[1]["chats"]
                if row.get("title") == "重复提问记录"]

    wait_for_wx(listed, "native history in the existing MC collection")
    row, = listed()
    assert row["chat_id"] == chat_id
    assert title_prompts == ["同文问题"]
    assert row["title_source"] == "auto"
    assert row["agy_native_title"] == "English from AGY history"
    assert len(frame._remote_api_history_collection_ui({"collection_page": True})[1]["chats"]) >= 1
    history = frame._remote_api_history_read_ui({"chat_id": chat_id, "limit": 1})[1]
    assert history["has_more"]
    assert not frame.chat_store.pending_outbox(pair_id="default", lane="notification")
    turn, = history["chat"]["turns"]
    assert (turn["question"], turn["answer"]) == ("同文问题", "完整正文和尾标")
    assert frame.chat_store.load_execution_steps(chat_id)[-1]["detail_text"] == "fixture output"
    requests = [json.loads(line) for line in trace.read_text(encoding="utf-8").splitlines()]
    assert "session/prompt" not in {item["method"] for item in requests}
    assert len({turn["turn_id"] for turn in frame.chat_store.load_turns(chat_id)}) == 2
    status, accepted = frame._remote_api_message_ui({"chat_id": chat_id, "text": "续聊", "model": "agy/main"})
    assert status == 200, accepted
    wait_for_wx(lambda: frame._remote_api_state_ui({"chat_id": chat_id})[1]["turns"][-1]["answer"]
                == "same native context", "continuation of the original native ID")
    frame._flush_chat_state_save()
    wait_for_wx(
        lambda: frame._remote_api_history_read_ui({"chat_id": chat_id})[1]["chat"]["agy_native_title"]
        == "AGY title from live event",
        "AGY live title saved and published",
    )
    live = frame._remote_api_history_read_ui({"chat_id": chat_id})[1]["chat"]
    assert (live["title"], live["agy_native_title"]) == ("重复提问记录", "AGY title from live event")
    assert title_prompts == ["同文问题"]
    status, alias = frame._remote_api_rename_chat_ui({"chat_id": chat_id, "title": "共享显示名"})
    assert status == 200, alias
    requests = [json.loads(line) for line in trace.read_text(encoding="utf-8").splitlines()]
    resumed, = [item["params"] for item in requests if item["method"] == "session/resume"]
    assert (resumed["sessionId"], resumed["cwd"]) == ("terminal-id", str(project))

    # An independent terminal advanced the store after the in-process session
    # was already open. Refresh must use a fresh ACP process to replay it.
    if provider_drive_path:
        legacy = frame._find_archived_chat(chat_id)
        legacy["agy_workspace"] = legacy["native_cwd"] = "/" + project.as_posix()
        frame.chat_store.upsert_chat(legacy)
        assert frame.chat_store.load_chat_summary(chat_id)["agy_workspace"] == legacy["agy_workspace"]
    source = json.loads(fixture.read_text(encoding="utf-8"))
    source["session"]["updatedAt"] = "2026-11-26T06:05:00Z"
    source["session"]["title"] = "新终端标题"
    source["turns"].extend([["续聊", "same native context"], ["独立终端续聊", "新的已结算回答"]])
    fixture.write_text(json.dumps(source), encoding="utf-8")
    def refreshed():
        rows = frame._remote_api_history_list_ui()[1]["chats"]
        return [row for row in rows if row["chat_id"] == chat_id and row["turn_count"] == 4]

    wait_for_wx(refreshed, "new external history", timeout=6)
    history = frame._remote_api_history_read_ui({"chat_id": chat_id, "limit": 1})[1]
    assert history["chat"]["turns"][0]["answer"] == "新的已结算回答"
    assert history["chat"]["title"] == "共享显示名"
    assert history["chat"]["agy_native_title"] == "新终端标题"
    assert frame.chat_store.load_chat_summary(chat_id)["title"] == "共享显示名"
    assert len(refreshed()) == 1
    # The application continuation produced one live final. ACP replay gives
    # neither a settled terminal event nor enough evidence to notify its tail.
    fact, = frame.chat_store.pending_outbox(pair_id="default", lane="notification")
    assert frame.chat_store.readable_answer(chat_id, turn_index=2)["message_id"] in fact["event_id"]
    requests = [json.loads(line) for line in trace.read_text(encoding="utf-8").splitlines()]
    replay_pids = {item["fixturePid"] for item in requests if item["method"] == "session/load"}
    assert len(replay_pids) == 2
    assert sum(item["method"] == "session/prompt" for item in requests) == 1




def test_native_history_scope_and_revision_preserve_existing_cache(tmp_path):
    from chat_store import ChatStore
    from native_history import NativeSessionIdentity, NativeSessionSnapshot

    store = ChatStore(tmp_path / "identities.db")
    store.initialize()
    scopes = [("default", "agy", "standard"), ("laptop", "agy", "standard"),
              ("default", "agy", "alternate"), ("default", "codex", "standard")]
    owners = []
    for pair, provider, storage in scopes:
        entry = NativeSessionSnapshot(NativeSessionIdentity(pair, provider, storage, "same-id"),
                                      "account", f"{provider}/main", str(tmp_path), "same title", 1,
                                      turns=[{"question": "same question", "answer_md": "full answer",
                                              "request_status": "done", "provider_user_message_id": "m1"}])
        owner, version = store.native_history_target(entry)
        assert version == 0
        assert store.merge_native_history(entry, expected_chat_id=owner)["turn_count"] == 1
        assert store.get_chat_read_state(owner, pair_id=pair)["latest_readable_seq"] > 0
        owners.append(owner)

    assert len(set(owners)) == len(scopes)
    assert len(store.list_chat_summaries()) == len(scopes)

    owner = owners[-1]
    revision = store.allocate_chat_revision(owner)
    entry.updated_at = 2
    entry.turns[0]["answer_md"] = "full"
    entry.turns.append(dict(entry.turns[0], provider_user_message_id="m2"))
    assert store.merge_native_history(entry, expected_chat_id=owner, expected_revision=revision - 1) is None
    assert len(store.load_turns(owner)) == 1
    assert store.merge_native_history(entry, expected_chat_id=owner, expected_revision=revision)["turn_count"] == 2
    assert store.load_turns(owner)[0]["answer_md"] == "full answer"
    store.delete_chat(owner)
    assert store.native_history_target(entry) == ("", 0)


def test_provider_busy_blocks_an_original_agy_session_until_a_fresh_check(
        frame, tmp_path, monkeypatch, wait_for_wx):
    script = tmp_path / "agy_fixture.py"
    script.write_text(FAKE_AGY, encoding="utf-8")
    trace = tmp_path / "trace.jsonl"
    source_path = tmp_path / "source.json"
    source = {"session": {"sessionId": "busy-original", "cwd": str(tmp_path),
                          "title": "External busy", "isRunning": True}, "turns": []}
    source_path.write_text(json.dumps(source), encoding="utf-8")
    monkeypatch.setenv("AGY_TRACE", str(trace))
    monkeypatch.setenv("AGY_SOURCE", str(source_path))
    monkeypatch.setenv("MC_AGY_EXECUTABLE", sys._base_executable)
    monkeypatch.setattr(AgyAcpClient, "command", staticmethod(
        lambda executable: [executable, "-u", str(script)]))
    _save_mc_agy_owner(frame, "busy-original", tmp_path)

    def row():
        return next((chat for chat in frame._remote_api_history_list_ui()[1]["chats"]
                     if chat["chat_id"] == "mc-busy-original" and chat.get("agy_native_title") == "External busy"), None)

    wait_for_wx(row, "discovered externally busy AGY session")
    chat_id = row()["chat_id"]

    def send(text):
        return frame._remote_api_message_ui({"chat_id": chat_id, "text": text, "model": "agy/main"})

    def turn():
        return frame._remote_api_state_ui({"chat_id": chat_id})[1]["turns"][-1]

    assert send("do not submit while busy")[0] == 200
    wait_for_wx(lambda: turn().get("request_status") != "pending", "busy result")
    assert "另一进程" in turn()["request_error"]
    assert not any(json.loads(line)["method"] == "session/prompt"
                   for line in trace.read_text(encoding="utf-8").splitlines())

    source["session"]["isRunning"] = False
    source_path.write_text(json.dumps(source), encoding="utf-8")
    assert send("explicitly retry after idle")[0] == 200
    wait_for_wx(lambda: turn().get("request_status") == "done", "same session becomes available")
    sent, = [json.loads(line) for line in trace.read_text(encoding="utf-8").splitlines()
             if json.loads(line)["method"] == "session/prompt"]
    assert sent["params"]["sessionId"] == "busy-original"


@pytest.mark.parametrize(("mismatch", "stored_status", "tool_status", "affirmative"), [
    ("", "unknown", "completed", False),
    ("", "unknown", "in_progress", False),
    ("", "cancelled", "completed", False),
    ("", "failed", "failed", False),
    ("", "unknown", "completed", True),
    *((mismatch, "unknown", "completed", True) for mismatch in ("session", "turn", "user", "answer")),
])
def test_native_replay_requires_affirmative_evidence_for_unknown_agy_turn(
        tmp_path, mismatch, stored_status, tool_status, affirmative):
    store = ChatStore(tmp_path / "chat.db")
    store.initialize()
    identity = NativeSessionIdentity("default", "agy", "fixture-store", "session")
    owner = identity.chat_id
    snapshot = NativeSessionSnapshot(
        identity, "fixture-account", "agy/main", str(tmp_path), "AGY",
        updated_at=100, chat_fields={"agy_session_id": identity.session_id},
    )
    chat = store.merge_native_history(snapshot, expected_chat_id=owner)
    error = "ACP disconnected before confirmation"
    chat.update(native_unresolved_turn={"index": 0, "message": error}, native_history_status=error)
    store.upsert_chat(chat)
    stored = {
        "question": "first", "answer_md": "partial", "request_status": stored_status,
        "provider_user_message_id": "user1", "agy_native_turn_id": "turn1",
        "agy_observed_message_id": "answer1", "terminal_notification_pair": identity.pair_id,
        **({"agy_partial_answer_md": "raw partial"} if stored_status == "unknown" else {}),
    }
    if mismatch == "session":
        stored["session_id"] = "other-session"
    elif field := {"turn": "agy_native_turn_id", "user": "provider_user_message_id",
                   "answer": "agy_observed_message_id"}.get(mismatch):
        stored[field] = "other-id"
    store.replace_turns(owner, [stored])
    store.append_execution_step(owner, {
        "turn_idx": 0, "thread_id": identity.session_id, "provider": "agy",
        "item_id": "tool:observed", "display_kind": "tool", "list_text": "Saved live tool",
    })

    def replay(*, with_successor):
        history = _AgyReplay(identity.session_id)
        rows = [("user", "turn1", "user1", "first"),
                ("agent", "turn1", "answer1", "partial then complete")]
        if with_successor:
            rows += [("user", "turn2", "user2", "second"),
                     ("agent", "turn2", "answer2", "second final")]
        for role, turn, message, body in rows:
            history.update({"sessionUpdate": f"{role}_message_chunk", "turnId": turn,
                            "messageId": message, "content": {"type": "text", "text": body}})
            if message == "answer1":
                for tool in ("observed", "replay-only"):
                    history.update({"sessionUpdate": "tool_call", "turnId": turn,
                                    "toolCallId": tool, "status": tool_status})
        snapshot.turns, snapshot.execution_steps = history.completed_history()
        if affirmative and with_successor:
            # Normalized evidence from a trusted adapter. Ordinary ACP replay
            # in this fixture emits neither a completion nor a stop reason.
            snapshot.turns[0]["native_final_explicit"] = True
        snapshot.updated_at += 100
        store.merge_native_history(snapshot, expected_chat_id=owner)
        return [(row["request_status"], row["answer_md"]) for row in store.load_turns(owner)]

    assert replay(with_successor=False) == [(stored_status, "partial")]
    assert store.load_chat_summary(owner)["native_history_status"] == error
    expected = [(stored_status, "partial")]
    if not mismatch:
        if affirmative:
            expected = [("done", "partial then complete")]
        expected.append(("done", "second final"))
    assert replay(with_successor=True) == expected
    assert store.load_chat_summary(owner)["native_history_status"] == ("" if affirmative and not mismatch else error)
    assert replay(with_successor=True) == expected
    first = store.load_turns(owner)[0]
    if stored_status == "unknown" and not (affirmative and not mismatch):
        assert first["agy_partial_answer_md"] == "raw partial"
    else:
        assert "agy_partial_answer_md" not in first
    steps = store.load_execution_steps(owner, 0)
    assert [step["item_id"] for step in steps] == (
        ["tool:observed"] if mismatch else ["tool:observed", "tool:replay-only"]
    )
    if not mismatch:
        assert steps[1]["status"] == tool_status


@pytest.mark.parametrize("evidence", ["explicit", "ambiguous", "extra", "other request", "stale revision"])
def test_agy_replay_reconciles_only_exact_sent_prefix_with_queued_tail(tmp_path, evidence):
    store = ChatStore(tmp_path / "chat.db")
    store.initialize()
    identity = NativeSessionIdentity("default", "agy", "fixture-store", "session")
    owner = "managed-agy"
    predecessor = {
        "model": "agy/main", "question": "Sent question", "request_status": "unknown",
        "agy_session_id": identity.session_id, "agy_native_turn_id": "turn",
        "provider_user_message_id": "user", "agy_observed_message_id": "answer",
        "terminal_notification_pair": identity.pair_id, "agy_partial_answer_md": "partial",
    }
    tail = [
        {"model": "agy/main", "question": "First queued", "request_status": "queued",
         "tool_settings": {"tool": "agy", "model": "gemini-4-carbon", "effort": "low"}},
        {"model": "system", "question": "", "answer_md": "MC marker"},
        {"model": "agy/main", "question": "Second queued", "request_status": "queued",
         "tool_settings": {"tool": "agy", "model": "gemini-4-neon", "effort": "high"}},
    ]
    store.upsert_chat({
        "id": owner, "model": "agy/main", "native_identity": identity.chat_id, "agy_session_id": identity.session_id,
        "native_account": "account", "native_unresolved_turn": {"index": 0, "message": "unknown"},
    })
    store.replace_turns(owner, [predecessor, *tail])
    matched = {
        "provider": "agy", "session_id": identity.session_id, "question": "Sent question",
        "agy_native_turn_id": "turn", "provider_user_message_id": "user", "provider_message_id": "answer",
        "answer_md": "Verified native answer", "request_status": "done",
        "native_final_explicit": evidence != "ambiguous",
    }
    if evidence == "other request":
        matched["provider_user_message_id"] = "other-user"
    replayed = [matched]
    if evidence == "extra":
        replayed.append(dict(matched, agy_native_turn_id="additional native turn"))
    snapshot = NativeSessionSnapshot(identity, "account", "agy/main", str(tmp_path), "AGY",
                                     updated_at=100, turns=replayed,
                                     legacy_fields={"agy_session_id": identity.session_id})
    assert store.native_history_target(snapshot)[0] == owner
    revision = store.get_clear_reconciliation_authority(owner)["revision"]
    store.merge_native_history(snapshot, expected_chat_id=owner,
                               expected_revision=revision + (evidence == "stale revision"))
    saved = store.load_chat(owner)
    assert saved["turns"][1:] == tail
    if evidence == "explicit":
        assert saved["native_unresolved_turn"] is None
        assert saved["turns"][0]["request_status"] == "done"
        assert saved["turns"][0]["answer_md"] == "Verified native answer"
    else:
        assert saved["native_unresolved_turn"]["index"] == 0
        assert saved["turns"][0] == predecessor


@pytest.mark.parametrize(("evidence", "expected"), [
    ("explicit", "done"),
    ("no terminal", "unknown"),
    ("duplicate prompt", "unknown"),
    ("different prompt", "unknown"),
])
def test_handoff_replay_can_recover_the_unique_exact_first_prompt_without_live_ids(tmp_path, evidence, expected):
    from uuid import uuid4

    store = ChatStore(tmp_path / "chat.db")
    store.initialize()
    identity = NativeSessionIdentity("default", "agy", "fixture-store", "dedicated-session")
    owner = str(uuid4())
    prompt = "过去对话\r\n本次提问：原文"
    chat = {
        "id": owner, "model": "agy/main", "native_identity": identity.chat_id,
        "native_account": "fixture-account", "agy_session_id": identity.session_id,
        "agy_handoff_source_id": "original-codex", "native_unresolved_turn": {"index": 0, "message": "未知"},
    }
    turn = {
        "question": "原文", "agy_handoff_prompt": prompt, "request_status": "unknown",
        "agy_session_id": identity.session_id, "terminal_notification_pair": identity.pair_id,
    }
    store.stage_agy_handoff(chat, turn)
    assert store.load_chat(owner) is None
    store.recover_agy_handoffs()
    assert store.unresolved_agy_handoff("original-codex")
    first = {
        "provider": "agy", "session_id": identity.session_id, "agy_native_turn_id": "native-turn",
        "provider_user_message_id": "native-user", "provider_message_id": "native-answer",
        "question": prompt if evidence != "different prompt" else "其他提问", "answer_md": "已核对原回复",
        "request_status": "done", "native_final_explicit": evidence != "no terminal",
    }
    turns = [first]
    if evidence == "duplicate prompt":
        turns.append(dict(first, agy_native_turn_id="another-turn"))
    snapshot = NativeSessionSnapshot(
        identity, "fixture-account", "agy/main", str(tmp_path), "AGY",
        updated_at=100, chat_fields={"agy_session_id": identity.session_id}, turns=turns,
    )
    assert store.native_history_target(snapshot)[0] == owner
    store.merge_native_history(snapshot, expected_chat_id=owner)
    recovered, = store.load_turns(owner)
    assert recovered["request_status"] == expected
    assert recovered["question"] == "原文"
    assert store.unresolved_agy_handoff("original-codex") is (expected == "unknown")
    if expected == "done":
        assert recovered["answer_md"] == "已核对原回复"
        assert recovered["provider_message_id"] == "native-answer"


@pytest.mark.parametrize("with_partial", [True, False])
def test_agy_process_exit_keeps_observed_ids_and_never_publishes_a_final(
        frame, tmp_path, monkeypatch, wait_for_wx_main_loop, with_partial):
    from shared_terminal_routes import dispatch_terminal

    script = tmp_path / "agy_interrupted.py"
    script.write_text(FAKE_AGY.replace(
        'update(session, "agent_message_chunk", content={"type": "text", "text": "same native context"})',
        r'''update(session, "user_message_chunk", turnId="native-turn", messageId="native-user",
               content={"type": "text", "text": "interrupted question"})
        if os.environ["AGY_SEND_PARTIAL"] == "yes":
            update(session, "agent_message_chunk", turnId="native-turn", messageId="native-part",
                   content={"type": "text", "text": "\n\n unfinished content"})
            while not Path("second-part").exists():
                __import__("time").sleep(.01)
            update(session, "agent_message_chunk", turnId="native-turn", messageId="native-part",
                   content={"type": "text", "text": "\n\n  第二段 **原文**  "})
        while not Path("exit-provider").exists():
            __import__("time").sleep(.01)
        sys.exit(3)''',
    ), encoding="utf-8")
    monkeypatch.setenv("AGY_SEND_PARTIAL", "yes" if with_partial else "no")
    trace = tmp_path / "trace.jsonl"
    source_path = tmp_path / "source.json"
    source_path.write_text(json.dumps({
        "session": {"sessionId": "original", "cwd": str(tmp_path), "title": "Original AGY"},
        "turns": [],
    }), encoding="utf-8")
    monkeypatch.setenv("AGY_TRACE", str(trace))
    monkeypatch.setenv("AGY_SOURCE", str(source_path))
    monkeypatch.setenv("MC_AGY_EXECUTABLE", sys._base_executable)
    monkeypatch.setattr(AgyAcpClient, "command", staticmethod(
        lambda executable: [executable, "-u", str(script)]))
    _save_mc_agy_owner(frame, "original", tmp_path)
    db = ChatStore(frame.chat_store.db_path)
    db.notification_sync(pair_id="default", device_id="private-device", baseline=0,
                         incarnation="test", secret="test")
    rows = lambda: [row for row in frame._remote_api_history_list_ui()[1]["chats"]
                    if row["chat_id"] == "mc-original" and row.get("agy_native_title") == "Original AGY"]
    wait_for_wx_main_loop(rows, "original AGY history")
    owner = rows()[0]["chat_id"]
    scope = {"provider": "agy", "chat_id": owner, "session_id": "original", "request_id": "b" * 32}
    assert dispatch_terminal(frame, "send", {**scope, "text": "interrupted question"})[0] == 200

    def has_native_id():
        return any(turn.get("agy_native_turn_id") == "native-turn" for turn in db.load_turns(owner))

    try:
        wait_for_wx_main_loop(has_native_id, "durable AGY identity before EOF")
        if with_partial:
            (tmp_path / "second-part").touch()
            wait_for_wx_main_loop(
                lambda: any("第二段" in turn.get("agy_partial_answer_md", "") for turn in db.load_turns(owner)),
                "second partial chunk saved before EOF",
            )
            saved_pending, = db.load_turns(owner)
            assert saved_pending["request_status"] == "pending"
            assert db.v2_writes_enabled
            frame._mark_chat_turns_dirty(owner, 0)
            with monkeypatch.context() as persistence:
                persistence.setattr(frame, "_remote_nats_transport",
                                    SimpleNamespace(protocol_version=2, subjects=SimpleNamespace(pair_id="default")))
                frame._persist_dirty_chat_turns(db, owner, [saved_pending])
            frame._persist_close_turn_facts(db, "default", owner, "Original AGY", 0, saved_pending)
            events = [json.loads(row["payload"]) for row in db.pending_outbox(pair_id="default", domain="events")]
            assert [event["body"]["kind"] for event in events if event["kind"] == "execution_entry"] == ["question"]
    finally:
        (tmp_path / "exit-provider").touch()
    wait_for_wx_main_loop(lambda: dispatch_terminal(frame, "watch", scope)[1].get("state") == "unknown",
                "typed unknown AGY outcome")
    assert dispatch_terminal(frame, "send", {**scope, "text": "interrupted question"})[0] == 200
    sent = [json.loads(line) for line in trace.read_text(encoding="utf-8").splitlines()
            if json.loads(line)["method"] == "session/prompt"]
    assert len(sent) == 1
    frame.Close()
    wait_for_wx_main_loop(lambda: getattr(frame, "_close_complete", False), "graceful partial save")
    db = ChatStore(db.db_path)
    stored, = db.load_turns(owner)
    assert stored["agy_native_turn_id"] == "native-turn"
    assert stored["provider_user_message_id"] == "native-user"
    assert stored["request_status"] == "unknown"
    assert not stored["answer_md"] and stored["request_recoverable"] is False
    expected_text = "\n\n unfinished content\n\n  第二段 **原文**  "
    if with_partial:
        assert stored["agy_observed_message_id"] == "native-part"
        assert stored["agy_partial_answer_md"] == expected_text
    else:
        assert "agy_partial_answer_md" not in stored
    assert not db.pending_outbox(pair_id="default", lane="notification")
    assert db.readable_answer(owner, turn_index=0) is None

    db.upsert_chat({"id": "unrelated", "title": "Unrelated"})
    reopened = main.ChatFrame()
    reopened.Hide()
    try:
        assert reopened._show_history_chat("unrelated", focus_answer_list=False)
        assert not any(row[0] == "partial_answer" for row in reopened.answer_meta)
        assert reopened._show_history_chat(owner, focus_answer_list=False)
        rows = [index for index, row in enumerate(reopened.answer_meta) if row[0] == "partial_answer"]
        if not with_partial:
            assert not rows
            return
        index, = rows
        assert reopened.answer_list.GetString(index) == "部分回答（结果未知），按 Enter 查看"
        reopened.answer_list.SetSelection(index)
        assert reopened._selected_read_target() is None
        assert reopened._selected_answer_viewer_payload() is None
        assert reopened._selected_answer_source_text() == ""
        viewed = []

        def observe_viewer(dialog):
            dialog.Show()
            viewed.append((dialog.GetTitle(), dialog.text_ctrl.GetValue(),
                           dialog._scratch_copy_text(), dialog.payload))
            return wx.ID_CLOSE

        monkeypatch.setattr(main.AnswerTextViewerDialog, "ShowModal", observe_viewer)
        activation = wx.CommandEvent(wx.wxEVT_LISTBOX_DCLICK, reopened.answer_list.GetId())
        activation.SetEventObject(reopened.answer_list)
        reopened.answer_list.GetEventHandler().ProcessEvent(activation)
        reopened._on_answer_key_down(SimpleNamespace(GetKeyCode=lambda: wx.WXK_RETURN,
                                                       Skip=lambda: None))
        assert viewed == [("部分回答（结果未知）", "\n" + expected_text, expected_text, None)] * 2
        assert db.readable_answer(owner, turn_index=0) is None
        status, response = reopened._remote_api_history_read_ui({"chat_id": owner})
        assert status == 200
        assert "agy_partial_answer_md" not in json.dumps(response, ensure_ascii=False)
        assert "第二段" not in json.dumps(response, ensure_ascii=False)
    finally:
        reopened.Close()
        wait_for_wx_main_loop(lambda: getattr(reopened, "_close_complete", False), "reloaded frame close")



def test_open_history_selects_latest_partial_answer_without_reading_an_older_final(frame):
    owner = "partial-following-final"
    frame.chat_store.upsert_chat({"id": owner, "title": "Two AGY turns", "model": "agy/main"})
    frame.chat_store.replace_turns(owner, [
        {"model": "agy/main", "question": "First question", "answer_md": "Older final",
         "request_status": "done"},
        {"model": "agy/main", "question": "Second question", "answer_md": "",
         "request_status": "unknown", "agy_partial_answer_md": "Newest partial"},
    ])
    frame.archived_chats.append(frame.chat_store.load_chat_summary(owner))
    assert frame._show_history_chat(owner)
    selected = frame.answer_meta[frame.answer_list.GetSelection()]
    assert selected[:2] == ("partial_answer", 1)
    assert frame.chat_store.get_chat_read_state(owner)["latest_readable_seq"] > 0
    assert frame.chat_store.get_chat_read_state(owner)["read_seq"] == 0
