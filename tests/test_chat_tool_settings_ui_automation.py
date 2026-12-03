import io
import json
import sqlite3
import sys
import threading

import pytest
import wx

from agy_acp import AGY_MODEL_ID
from codex_client import CodexEvent, DEFAULT_CODEX_MODEL
from codex_worker_process import CodexWorkerRuntime
from codex_worker_protocol import make_ui_request
from mc_frame_settings import REQUESTING_TEXT
from test_codex_native_history import codex_homes, real_codex


def test_chat_tools_have_keyboard_order_and_accessible_names(frame, wait_for_wx, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("CODEX_BIN", str(tmp_path / "unavailable.exe"))
    frame.Show()
    frame.Raise()
    frame.new_chat_button.SetFocus()
    wait_for_wx(frame.new_chat_button.HasFocus, "focus on new chat")
    for name in ("工具", "模型", "推理强度", "速度"):
        control = wx.Window.FindFocus()
        tab = wx.KeyEvent(wx.wxEVT_KEY_DOWN)
        tab.SetKeyCode(wx.WXK_TAB)
        tab.SetEventObject(control)
        control.GetEventHandler().ProcessEvent(tab)
        wait_for_wx(lambda: wx.Window.FindFocus() and wx.Window.FindFocus().GetName() == name,
                    f"focus on {name}")

    assert frame.tool_combo.GetItems() == ["Codex", "AGY", "Kimi Code", "ChatGPT 网页版", "其他"]


def choose(combo, label):
    assert combo.SetStringSelection(label)
    event = wx.CommandEvent(wx.wxEVT_COMBOBOX, combo.GetId())
    event.SetEventObject(combo)
    combo.GetEventHandler().ProcessEvent(event)


def send(frame, question):
    frame.input_edit.SetValue(question)
    event = wx.CommandEvent(wx.wxEVT_BUTTON, frame.send_button.GetId())
    event.SetEventObject(frame.send_button)
    frame.send_button.GetEventHandler().ProcessEvent(event)
    assert frame.input_edit.GetValue() == ""


def choose_menu(menu, label):
    item = next(item for item in menu.GetMenuItems() if item.GetItemLabelText() == label)
    menu.ProcessEvent(wx.CommandEvent(wx.wxEVT_MENU, item.GetId()))


@pytest.mark.parametrize(("speed", "label"), [("fast", "快速"), ("flex", "Flex")])
def test_new_codex_chat_inherits_desktop_selection_after_restart(frame, monkeypatch, wait_for_wx, speed, label):
    catalog = {
        "models": [
            {"model": "sol", "displayName": "Sol"},
            {"model": "astra", "displayName": "Astra",
             "supportedReasoningEfforts": [{"reasoningEffort": "high"}],
             "serviceTiers": [{"id": "fast", "name": "Fast"}, {"id": "flex", "name": "Flex"}]},
        ],
        "modes": [{"mode": "plan"}],
        "default_model": "sol",
    }
    monkeypatch.setattr("mc_frame_tool_settings.CodexAppServerClient.read_tool_settings_catalog",
                        lambda _client: catalog)
    frame.Show()
    frame.model_combo.SetFocus()
    wait_for_wx(lambda: "Astra" in frame.model_combo.GetItems(), "Codex model catalog")

    choose(frame.model_combo, "Astra")
    choose(frame.codex_speed_combo, label)
    choose_menu(frame._tool_mode_menu, "计划模式")

    event = wx.CommandEvent(wx.wxEVT_BUTTON, frame.new_chat_button.GetId())
    event.SetEventObject(frame.new_chat_button)
    frame.new_chat_button.GetEventHandler().ProcessEvent(event)
    assert frame.model_combo.GetStringSelection() == "Astra"
    assert frame.reasoning_combo.GetStringSelection() == "高"
    assert frame.codex_speed_combo.GetStringSelection() == label
    assert any(item.IsChecked() and item.GetItemLabelText() == "计划模式"
               for item in frame._tool_mode_menu.GetMenuItems())

    frame._load_state()
    assert frame.model_combo.GetStringSelection() == "Astra"
    assert frame.codex_speed_combo.GetStringSelection() == label
    started = []
    monkeypatch.setattr(frame, "_start_codex_worker_for_turn",
                        lambda _owner, index, *_args: started.append(frame.active_session_turns[index]))
    monkeypatch.setattr(frame, "_schedule_first_question_auto_title", lambda *_: None)
    assert frame._remote_api_message_ui({"chat_id": frame.active_chat_id, "text": "Check speed"})[0] == 200
    assert started[0]["tool_settings"]["speed"] == speed


def test_remote_kimi_chat_inherits_desktop_defaults_and_keeps_its_own_unsent_selection(
    frame, monkeypatch, wait_for_wx,
):
    catalog = {
        "models": [
            {"model": "default-id", "display_name": "Kimi First"},
            {"model": "alternate-id", "display_name": "Kimi Second",
             "support_efforts": ["off", "on"], "default_effort": "off"},
        ],
        "default_model": "default-id",
    }
    monkeypatch.setattr("mc_frame_tool_settings.KimiServerClient.start", lambda _client: None)
    monkeypatch.setattr("mc_frame_tool_settings.KimiServerClient.read_tool_settings_catalog",
                        lambda _client: catalog)
    choose(frame.tool_combo, "Kimi Code")
    wait_for_wx(lambda: "Kimi Second" in frame.model_combo.GetItems(), "Kimi model catalog")
    choose(frame.model_combo, "Kimi Second")
    choose(frame.reasoning_combo, "开启")
    choose_menu(frame._tool_mode_menu, "计划模式")
    permissions = next(item.GetSubMenu() for item in frame._tool_mode_menu.GetMenuItems() if item.IsSubMenu())
    choose_menu(permissions, "免审批")

    status, result = frame._remote_api_new_chat_ui({"chat_id": "kimi-first", "model": "kimi/main"})
    assert (status, result["accepted"]) == (200, True)
    assert frame.model_combo.GetStringSelection() == "Kimi Second"
    assert frame.reasoning_combo.GetStringSelection() == "开启"
    assert permissions.FindItemByPosition(2).IsChecked()

    status, result = frame._remote_api_new_chat_ui({"chat_id": "kimi-next", "model": "kimi/main"})
    assert (status, result["accepted"]) == (200, True)
    choose(frame.reasoning_combo, "关闭")
    choose_menu(permissions, "逐次询问")
    assert frame._show_history_chat("kimi-first", focus_answer_list=False)
    assert frame.reasoning_combo.GetStringSelection() == "开启"
    assert permissions.FindItemByPosition(2).IsChecked()

    status, result = frame._remote_api_new_chat_ui({"chat_id": "kimi-after-history", "model": "kimi/main"})
    assert (status, result["accepted"]) == (200, True)
    frame._load_state()
    assert frame.model_combo.GetStringSelection() == "Kimi Second"
    assert frame.reasoning_combo.GetStringSelection() == "关闭"
    assert permissions.FindItemByPosition(1).IsChecked()

    frame._apply_kimi_settings_catalog({
        "models": [{"model": "replacement", "display_name": "Kimi Replacement",
                    "support_efforts": ["on"], "default_effort": "on"}],
        "default_model": "replacement",
    }, "")
    status, result = frame._remote_api_new_chat_ui({"chat_id": "kimi-retired", "model": "kimi/main"})
    assert (status, result["accepted"]) == (200, True)
    assert frame.model_combo.GetStringSelection() == "Kimi Replacement"
    assert frame.reasoning_combo.GetStringSelection() == "开启"
    assert permissions.FindItemByPosition(1).IsChecked()
    assert any(item.IsChecked() and item.GetItemLabelText() == "计划模式"
               for item in frame._tool_mode_menu.GetMenuItems())


@pytest.mark.parametrize("catalog_changed", [False, True])
def test_agy_new_chat_inherits_desktop_settings(frame, monkeypatch, tmp_path, wait_for_wx, catalog_changed):
    options = [
        {"id": "model", "category": "model", "current": "gemini-4-neon", "options": [
            {"value": "gemini-4-neon", "label": "Neon", "efforts": ["low", "high"]},
            {"value": "alternate", "label": "Alternate", "efforts": ["low", "high"]},
        ]},
        {"id": "thought", "category": "thought_level", "current": "high", "options": [
            {"value": "low", "label": "Low"}, {"value": "high", "label": "High"},
        ]},
        {"id": "mode", "category": "mode", "current": "auto", "options": [
            {"value": "auto", "label": "Auto"}, {"value": "plan", "label": "Plan"},
        ]},
    ]

    class NativeClient:
        def __init__(self, _executable, _cwd):
            self.options = ([dict(options[0], options=options[0]["options"][:1]), *options[1:]]
                            if catalog_changed else options)

        def initialize(self):
            pass

        def open_session(self, _session_id):
            self.session_id = "native-created"

        def native_owner(self, _pair):
            return "test-owner"

        def native_storage(self):
            return "test-store"

        def native_account(self):
            return "test-account"

        def close(self):
            pass

    monkeypatch.setattr("mc_frame_agy.AgyAcpClient", NativeClient)
    monkeypatch.setattr("mc_frame_agy.find_agy_executable", lambda: "agy.exe")
    monkeypatch.setattr("agy_settings.read_catalog", lambda *_args: options)
    monkeypatch.setattr(frame, "_workspace_dir_for_codex", lambda: str(tmp_path))
    spoken = []
    monkeypatch.setattr(frame, "_speak_text_via_screen_reader", spoken.append)

    try:
        choose(frame.tool_combo, "AGY")
        wait_for_wx(lambda: "Alternate" in frame.model_combo.GetItems(), "AGY model catalog")
        choose(frame.model_combo, "Alternate")
        choose(frame.reasoning_combo, "低")
        choose_menu(frame._tool_mode_menu, "计划")

        event = wx.CommandEvent(wx.wxEVT_BUTTON, frame.new_chat_button.GetId())
        event.SetEventObject(frame.new_chat_button)
        frame.new_chat_button.GetEventHandler().ProcessEvent(event)
        wait_for_wx(lambda: "已开始 AGY 聊天" in frame.GetStatusBar().GetStatusText(), "new AGY chat")
        status = frame.GetStatusBar().GetStatusText()
        assert ("已改用当前工具目录的默认值" in status) == catalog_changed
        assert len([notice for notice in spoken if "已改用当前工具目录的默认值" in notice]) == int(catalog_changed)
        frame._load_state()
        assert frame.model_combo.GetStringSelection() == ("Neon" if catalog_changed else "Alternate")
        assert frame.reasoning_combo.GetStringSelection() == "低"
        assert any(item.IsChecked() and item.GetItemLabelText() == "计划"
                   for item in frame._tool_mode_menu.GetMenuItems())
    finally:
        frame._close_agy_clients()


@pytest.fixture
def codex_model_request_gate():
    started, release = threading.Event(), threading.Event()
    yield started, release
    release.set()


@real_codex
def test_codex_keeps_completed_history_after_model_and_effort_changes(
    codex_homes, frame, wait_for_wx, wait_for_wx_main_loop, monkeypatch, codex_model_request_gate,
):
    _ordinary, _private, work, _other_work, calls, _native = codex_homes
    monkeypatch.setattr(frame, "_workspace_dir_for_codex", lambda: str(work))
    frame.Show()
    frame.model_combo.SetFocus()
    wait_for_wx(lambda: {"GPT-6.2-Sol", "GPT-6.2-Astra"} <= set(frame.model_combo.GetItems()),
                "native Codex model catalog", timeout=30)

    def submit(question):
        count = len(frame.active_session_turns)
        send(frame, question)
        wait_for_wx(lambda: len(frame.active_session_turns) == count + 1
                    and frame.active_session_turns[-1].get("request_status") in {"done", "failed"},
                    f"the answer to {question}", timeout=20)
        turn = frame.active_session_turns[-1]
        assert turn["request_status"] == "done", turn.get("request_error")
        assert "CODX_08_FULL_TAIL" in turn["answer_md"]
        return turn

    choose(frame.model_combo, "GPT-6.2-Sol")
    choose(frame.reasoning_combo, "中")
    first = submit("Seed phrase ORCHARD_801")
    second = submit("Seed phrase RIVER_802")
    choose(frame.model_combo, "GPT-6.2-Astra")
    model_only = submit("Check MODEL_ONLY_803")
    choose(frame.reasoning_combo, "高")
    effort_only = submit("Check EFFORT_ONLY_804")
    choose(frame.model_combo, "GPT-6.2-Sol")
    choose(frame.reasoning_combo, "极高")
    both = submit("Check BOTH_805")

    native_ids = {turn.get("codex_thread_id") for turn in (first, second, model_only, effort_only, both)}
    assert None not in native_ids and "" not in native_ids and len(native_ids) == 1
    assert len({turn["codex_turn_id"] for turn in (first, second, model_only, effort_only, both)}) == 5
    assert [(call["model"], call["reasoning"]["effort"]) for call in calls] == [
        ("gpt-6.2-sol", "medium"), ("gpt-6.2-sol", "medium"), ("gpt-6.2-astra", "medium"),
        ("gpt-6.2-astra", "high"), ("gpt-6.2-sol", "xhigh"),
    ]
    assert all("ORCHARD_801" in str(call["input"]) and "RIVER_802" in str(call["input"]) for call in calls[2:])

    started, release = codex_model_request_gate
    send(frame, "MC_SETTINGS_HOLD")
    wait_for_wx(started.is_set, "an outstanding native turn", timeout=10)
    choose(frame.model_combo, "GPT-6.2-Astra")
    choose(frame.reasoning_combo, "低")
    choose(frame.codex_speed_combo, "快速")
    send(frame, "Queued change FIRST_807")
    choose(frame.model_combo, "GPT-6.2-Sol")
    choose(frame.reasoning_combo, "高")
    choose(frame.codex_speed_combo, "标准")
    send(frame, "Queued change SECOND_808")
    assert [turn["request_status"] for turn in frame.active_session_turns[-2:]] == ["queued", "queued"]
    assert len(calls) == 6
    release.set()
    wait_for_wx_main_loop(lambda: all(turn.get("request_status") == "done" for turn in frame.active_session_turns[-3:]),
                "both queued requests and the held turn complete", timeout=25)
    assert {turn["codex_thread_id"] for turn in frame.active_session_turns} == native_ids
    assert len({turn["codex_turn_id"] for turn in frame.active_session_turns}) == 8
    assert "FIRST_807" in str(calls[6]["input"][-1])
    assert "SECOND_808" in str(calls[7]["input"][-1])
    assert [(call["model"], call["reasoning"]["effort"], call.get("service_tier")) for call in calls[-2:]] == [
        ("gpt-6.2-astra", "low", "priority"), ("gpt-6.2-sol", "high", None),
    ]


@real_codex
def test_explicit_config_queues_behind_turn_started_with_native_defaults(
    codex_homes, frame, wait_for_wx, wait_for_wx_main_loop, monkeypatch, codex_model_request_gate,
):
    _ordinary, _private, work, _other_work, calls, _native = codex_homes
    monkeypatch.setattr(frame, "_workspace_dir_for_codex", lambda: str(work))
    started, release = codex_model_request_gate
    frame.Show()
    send(frame, "MC_SETTINGS_HOLD with legacy config")
    wait_for_wx(started.is_set, "the legacy-config native turn", timeout=10)
    frame.model_combo.SetFocus()
    wait_for_wx(lambda: "GPT-6.2-Astra" in frame.model_combo.GetItems(), "native Codex model catalog", timeout=20)
    choose(frame.model_combo, "GPT-6.2-Astra")
    choose(frame.reasoning_combo, "高")
    send(frame, "Independent new settings MC_SETTINGS_LEGACY_FOLLOWUP")
    assert frame.active_session_turns[-1]["request_status"] == "queued"
    release.set()
    wait_for_wx_main_loop(lambda: all(turn["request_status"] == "done" for turn in frame.active_session_turns),
                "the original and independent Codex turns", timeout=20)
    first, last = frame.active_session_turns
    assert first["codex_thread_id"] == last["codex_thread_id"]
    assert first["codex_turn_id"] != last["codex_turn_id"]
    assert len(calls) == 2
    assert (calls[-1]["model"], calls[-1]["reasoning"]["effort"]) == ("gpt-6.2-astra", "high")

@pytest.fixture
def codex_queue(frame, monkeypatch):
    chat_id = "queued-codex-chat"
    thread_id = "019d36ab-804a-73a2-a2dd-7a17e181628f"
    turn_id = "019d36b3-0a1c-7c61-aed9-387f6afbb9f9"
    turns = [
        {"question": "Previous question", "answer_md": "Previous answer",
         "model": DEFAULT_CODEX_MODEL, "request_status": "done",
         "codex_thread_id": thread_id, "codex_turn_id": turn_id},
        {"question": "First queued question", "request_question": "First queued question",
         "model": DEFAULT_CODEX_MODEL, "request_status": "queued", "codex_settings_force_new": True,
         "tool_settings": {"tool": "codex", "model": "gpt-6.2-astra", "effort": "low"}},
        {"question": "Second queued question", "request_question": "Second queued question",
         "model": DEFAULT_CODEX_MODEL, "request_status": "queued", "codex_settings_force_new": True,
         "tool_settings": {"tool": "codex", "model": "gpt-6.2-sol", "effort": "high"}},
    ]
    chat = {"id": chat_id, "title": "Codex queue", "model": DEFAULT_CODEX_MODEL,
            "codex_thread_id": thread_id, "codex_turn_id": turn_id, "turns": turns}
    frame.chat_store.upsert_chat(chat)
    frame.chat_store.replace_turns(chat_id, turns)
    started = []
    submitted = threading.Event()

    def record_start(*args, **kwargs):
        started.append(args)
        submitted.set()

    monkeypatch.setattr(frame, "_run_codex_turn_worker", record_start)
    monkeypatch.setattr(frame, "_request_codex_chat_information", lambda *_: None)
    monkeypatch.setattr(frame, "_schedule_first_question_auto_title", lambda *_: None)
    return chat, started, submitted


def test_codex_queue_starts_while_status_is_pending(frame, codex_queue, monkeypatch, wait_for_wx_main_loop):
    chat, started, submitted = codex_queue
    frame.active_chat_id = frame.current_chat_id = chat["id"]
    frame.active_session_turns = chat["turns"]
    frame._current_chat_state = chat
    chat["codex_turn_active"] = frame.active_codex_turn_active = True
    chat["turns"][0].update(request_status="pending", answer_md=REQUESTING_TEXT)
    monkeypatch.setattr(frame, "_start_codex_local_command_worker_for_turn", lambda *_: None)
    send(frame, "/status")
    assert chat["turns"][3]["local_command"] == "status"
    frame._on_codex_event_for_chat(chat["id"], CodexEvent(
        type="turn_completed", status="completed", text="Previous answer",
        thread_id=chat["codex_thread_id"], turn_id=chat["codex_turn_id"],
        data={"turn_idx": 0, "completion_owners": [{"turn_idx": 0, "context_generation": 0}]},
    ))
    wait_for_wx_main_loop(submitted.is_set, "durable claim before the Codex worker starts")
    assert len(started) == 1
    assert started[0][0:3] == (chat["id"], 1, "First queued question")
    assert [turn["request_status"] for turn in chat["turns"]] == ["done", "pending", "queued", "pending"]


@pytest.mark.parametrize("restore", ["startup", "history"])
def test_persisted_codex_queue_resumes_in_order(frame, codex_queue, wait_for_wx, restore):
    chat, started, submitted = codex_queue
    # Old builds could persist the status command as active Codex work.
    frame.chat_store.upsert_chat({**chat, "codex_turn_active": True})
    if restore == "startup":
        state = {"active_chat_id": chat["id"], "active_codex_turn_active": True}
        frame.state_path.write_text(json.dumps(state), encoding="utf-8")
        frame._load_state()
    else:
        frame.archived_chats = frame.chat_store.list_chat_summaries()
        assert frame._show_history_chat(chat["id"], focus_answer_list=False)

    wait_for_wx(submitted.is_set, "durable claim before the Codex worker starts")
    assert len(started) == 1
    assert started[0][0:3] == (chat["id"], 1, "First queued question")
    _, turns, _ = frame._chat_target_for_request(chat["id"])
    assert [turn["request_status"] for turn in turns] == ["done", "pending", "queued"]
    assert turns[1]["tool_settings"]["model"] == "gpt-6.2-astra"


def test_codex_clear_cancels_previous_settings_queue(frame, codex_queue, monkeypatch, wx_app):
    chat, started, _ = codex_queue
    frame.active_chat_id = frame.current_chat_id = chat["id"]
    frame.active_session_turns = chat["turns"]
    frame._current_chat_state = chat
    commands = []
    monkeypatch.setattr(frame, "_start_codex_local_command_worker_for_turn", lambda *args: commands.append(args))
    frame._schedule_next_codex_tool_turn(chat["id"])
    send(frame, "/clear")
    wx_app.ProcessPendingEvents()
    assert [turn["request_status"] for turn in chat["turns"]] == ["done", "queued", "queued", "pending"]

    frame._run_codex_local_command_worker(*commands[0])
    wx_app.ProcessPendingEvents()

    assert not started
    assert [turn["request_status"] for turn in chat["turns"]] == ["done", "cancelled", "cancelled", "done"]


def test_agy_chat_rejects_codex_selection_and_keeps_draft(frame, monkeypatch, tmp_path):
    assert frame._on_new_chat_clicked(None)
    chat = frame._current_chat_state
    chat.update(model=AGY_MODEL_ID, agy_workspace=str(tmp_path), agy_session_id="agy-existing")
    original_turns = list(frame.active_session_turns)
    frame._apply_selected_chat_model_to_combo(chat)
    choose(frame.tool_combo, "Codex")
    messages = []
    monkeypatch.setattr(wx, "MessageBox", lambda message, *_: messages.append(message))
    started = []
    monkeypatch.setattr(frame, "_start_agy_worker_for_turn", lambda *args, **kwargs: started.append(args))
    source = frame.active_chat_id
    draft = "  保留原聊天里的提问  "
    frame.input_edit.ChangeValue(draft)
    frame.input_edit.SetSelection(2, 5)

    event = wx.CommandEvent(wx.wxEVT_BUTTON, frame.send_button.GetId())
    event.SetEventObject(frame.send_button)
    frame.send_button.GetEventHandler().ProcessEvent(event)

    assert messages == ["此聊天使用 AGY。请选回 AGY，或新建聊天后使用所选工具。"]
    assert frame.input_edit.GetValue() == draft
    assert frame.input_edit.GetSelection() == (2, 5)
    assert frame.active_chat_id == source
    assert frame.active_session_turns == original_turns
    assert not started


@pytest.mark.parametrize(("provider", "session_key"), [("codex", "codex_thread_id"), ("kimi", "kimi_session_id")])
def test_settings_fifo_claim_survives_interruption(frame, monkeypatch, wx_app, wait_for_wx, provider, session_key):
    model = f"{provider}/main"
    chat_id = f"archived-{provider}"
    store = frame.chat_store
    turn = {"model": model, "question": "Original", "request_question": "Original", "request_status": "queued"}
    chat = {"id": chat_id, "model": model, session_key: "native-session", "turns": [turn]}
    store.upsert_chat(chat)
    store.replace_turns(chat_id, [turn])
    frame.archived_chats = store.list_chat_summaries()
    monkeypatch.setattr(frame, "_request_kimi_settings_catalog", lambda: None)
    monkeypatch.setattr(frame, "_request_native_history_refresh", lambda: None)
    monkeypatch.setattr(frame, "_defer_chat_state_save", lambda: None)
    monkeypatch.setattr(frame, "_defer_codex_state_save", lambda: None)
    entries = []

    def start(owner, index, question, worker_model):
        assert (owner, index, question, worker_model) == (chat_id, 0, "Original", model)
        persisted, = store.load_turns(chat_id)
        assert persisted["request_status"] == "pending"
        assert persisted["tool_queue_claimed"] is True
        entries.append(persisted)

    monkeypatch.setattr(frame, f"_start_{provider}_worker_for_turn", start)
    assert frame._show_history_chat(chat_id, focus_answer_list=False)
    wait_for_wx(lambda: len(entries) == 1, "durable FIFO admission")
    # The delayed GUI save never ran. An older queued snapshot also cannot
    # undo a committed claim for this exact row.
    store.replace_turns_from(chat_id, [turn])
    frame._chat_turn_dirty_from.clear()
    frame.archived_chats = store.list_chat_summaries()
    assert frame._show_history_chat(chat_id, focus_answer_list=False)
    wx_app.ProcessPendingEvents()
    assert len(entries) == 1
    assert store.load_turns(chat_id) == entries


def test_cold_catalogs_keep_the_visible_chats_settings_and_draft(frame, monkeypatch):
    notices = []
    monkeypatch.setattr(wx, "MessageBox", lambda message, *_: notices.append(message))
    monkeypatch.setattr(frame, "_request_codex_settings_catalog", lambda: None)
    monkeypatch.setattr(frame, "_request_kimi_settings_catalog", lambda: None)
    monkeypatch.setattr(frame, "_schedule_first_question_auto_title", lambda *_: None)
    models = [{"model": name, "supportedReasoningEfforts": [{"reasoningEffort": effort}],
               "defaultReasoningEffort": effort}
              for name, effort in (("sol", "medium"), ("astra", "high"))]
    codex_catalog = {"models": models, "modes": [{"mode": "plan"}], "default_model": "sol"}

    def restore(owner, model, effort, mode):
        chat = {"id": owner, "model": DEFAULT_CODEX_MODEL, "turns": [
            {"model": DEFAULT_CODEX_MODEL, "tool_settings": {"tool": "codex", "model": model,
                                                            "effort": effort, "mode": mode}}]}
        frame._current_chat_state = chat
        frame.active_chat_id = frame.current_chat_id = owner
        frame.active_session_turns = chat["turns"]
        frame._apply_selected_chat_model_to_combo(chat)
        return chat

    astra = restore("astra-owner", "astra", "high", "plan")
    frame.input_edit.SetValue("Do not discard")
    assert not frame._on_send_clicked(None)
    assert frame.input_edit.GetValue() == "Do not discard"
    assert "Codex" in notices[-1]
    restore("sol-owner", "sol", "medium", "default")
    frame._apply_codex_settings_catalog(codex_catalog, "")
    assert frame._pending_tool_settings()["model"] == "sol"
    frame._apply_selected_chat_model_to_combo(astra)
    selected = frame._pending_tool_settings()
    assert (selected["model"], selected["effort"], selected["mode"]) == ("astra", "high", "plan")

    restore("old-owner", "retired-model", "medium", "default")
    assert not frame._pending_tool_settings()["model"]
    assert not frame._on_send_clicked(None)
    assert frame.input_edit.GetValue() == "Do not discard"
    choose(frame.model_combo, "sol")
    assert not frame._desktop_tool_settings_error(frame._pending_tool_settings())

    frame._select_tool_route("kimi/main")
    frame.input_edit.SetValue("Kimi draft")
    assert not frame._on_send_clicked(None)
    assert frame.input_edit.GetValue() == "Kimi draft"
    assert "Kimi Code" in notices[-1]
    frame._apply_kimi_settings_catalog({"models": [{"model": "default-id"}], "default_model": "default-id"}, "")
    started = []
    monkeypatch.setattr(frame, "_start_kimi_worker_for_turn",
                        lambda *_: started.append(frame.active_session_turns[-1]["tool_settings"]))
    assert frame._on_send_clicked(None)
    assert started[0]["model"] == "default-id"
    assert not frame.input_edit.GetValue()


def test_settings_claim_waits_off_ui_and_rejects_changed_revision(frame, monkeypatch, wait_for_wx):
    chat_id = "locked-codex"
    turn = {"model": DEFAULT_CODEX_MODEL, "question": "Original", "request_question": "Original",
            "request_status": "queued"}
    chat = {"id": chat_id, "model": DEFAULT_CODEX_MODEL, "codex_thread_id": "native-session", "turns": [turn]}
    frame.archived_chats = [chat]
    store = frame.chat_store
    store.upsert_chat(chat)
    store.replace_turns(chat_id, [turn])
    real_claim = store.claim_native_tool_turn
    entered = threading.Event()
    committed = threading.Event()
    resume = threading.Event()
    calls = []

    def gated_claim(*args):
        entered.set()
        claimed = real_claim(*args)
        if claimed:
            committed.set()
        assert resume.wait(5)
        return claimed

    monkeypatch.setattr(store, "claim_native_tool_turn", gated_claim)
    monkeypatch.setattr(frame, "_start_codex_worker_for_turn", lambda *args: calls.append(args))
    pulse = []
    lock = sqlite3.connect(store.db_path)
    try:
        lock.execute("BEGIN IMMEDIATE")
        wx.CallAfter(frame._launch_next_codex_tool_turn, chat_id)
        wx.CallAfter(pulse.append, "UI alive")
        wait_for_wx(lambda: entered.is_set() and pulse, "wx handler while SQLite is write-locked", timeout=2)
        assert not committed.is_set()
        lock.rollback()
        wait_for_wx(committed.is_set, "durable claim after write lock releases")
        chat["revision"] = store.allocate_chat_revision(chat_id)
        resume.set()
        wait_for_wx(lambda: chat_id not in frame._native_tool_queue_claims, "late claim rejected")
        assert not calls
    finally:
        resume.set()
        lock.close()


def test_remote_codex_tool_settings_update_only_the_target_chat(frame, monkeypatch, wait_for_wx):
    catalog = {
        "models": [
            {"model": "sol", "displayName": "Sol"},
            {"model": "astra", "displayName": "Astra",
             "supportedReasoningEfforts": [{"reasoningEffort": "high"}],
             "additionalSpeedTiers": ["fast"]},
        ],
        "modes": [{"mode": "plan"}],
        "default_model": "sol",
    }
    monkeypatch.setattr("mc_frame_tool_settings.CodexAppServerClient.read_tool_settings_catalog",
                        lambda _client: catalog)
    frame.Show()
    frame.model_combo.SetFocus()
    wait_for_wx(lambda: "Astra" in frame.model_combo.GetItems(), "Codex model catalog")
    assert frame._remote_api_new_chat_ui({"chat_id": "settings-A", "model": DEFAULT_CODEX_MODEL})[0] == 200
    assert frame._remote_api_new_chat_ui({"chat_id": "settings-B", "model": DEFAULT_CODEX_MODEL})[0] == 200
    status, loaded = frame._remote_api_tool_settings_get_ui({"chat_id": "settings-A"})
    assert status == 200
    assert loaded["tool"] == "codex"
    assert loaded["options"]["model_options"]["astra"]["speeds"] == [
        ("standard", "标准"), ("fast", "快速"),
    ]
    status, saved = frame._remote_api_tool_settings_set_ui({
        "chat_id": "settings-A",
        "settings": {"model": "astra", "effort": "high", "speed": "fast", "mode": "plan"},
    })
    assert status == 200
    assert saved["settings"] == {"model": "astra", "effort": "high", "speed": "fast", "mode": "plan"}
    assert frame.model_combo.GetStringSelection() != "Astra"
    assert frame._remote_api_tool_settings_set_ui({
        "chat_id": "settings-A", "settings": {"model": "sol", "speed": "fast"},
    })[0] == 400
    assert frame._show_history_chat("settings-A", focus_answer_list=False)
    assert frame.model_combo.GetStringSelection() == "Astra"
    assert frame.codex_speed_combo.GetStringSelection() == "快速"
    assert frame._remote_api_new_chat_ui({"chat_id": "settings-C", "model": DEFAULT_CODEX_MODEL})[0] == 200
    assert frame.model_combo.GetStringSelection() != "Astra"


def test_remote_codex_speed_change_queues_with_snapshot(frame, monkeypatch, wait_for_wx_main_loop):
    frame._apply_codex_settings_catalog({
        "models": [{"model": "sol", "displayName": "Sol", "additionalSpeedTiers": ["fast"]}],
        "modes": [],
        "default_model": "sol",
    }, "")
    owner = "remote-settings-queue"
    assert frame._remote_api_new_chat_ui({"chat_id": owner, "model": DEFAULT_CODEX_MODEL})[0] == 200
    monkeypatch.setattr(frame, "_schedule_first_question_auto_title", lambda *_: None)
    started = []

    def start(chat_id, turn_idx, text, model, **_):
        turn = frame.active_session_turns[turn_idx]
        started.append((text, turn.get("tool_settings", {}).get("speed")))

    monkeypatch.setattr(frame, "_run_codex_turn_worker", start)
    monkeypatch.setattr(frame, "_request_codex_chat_information", lambda *_: None)
    assert frame._remote_api_tool_settings_set_ui({
        "chat_id": owner, "settings": {"model": "sol", "speed": "standard"},
    })[0] == 200
    assert frame._remote_api_message_ui({"chat_id": owner, "text": "first"})[0] == 200
    wait_for_wx_main_loop(lambda: len(started) == 1, "first remote worker")
    assert started == [("first", "standard")]

    assert frame._remote_api_tool_settings_set_ui({
        "chat_id": owner, "settings": {"speed": "fast"},
    })[0] == 200
    assert frame._remote_api_message_ui({"chat_id": owner, "text": "second"})[0] == 200
    first, second = frame.active_session_turns
    assert second["request_status"] == "queued"
    assert started == [("first", "standard")]
    assert frame._remote_api_tool_settings_set_ui({
        "chat_id": owner, "settings": {"speed": "standard"},
    })[0] == 200
    first["request_status"] = "done"
    frame._mark_chat_turns_dirty(owner, 0)
    frame._save_state()
    wait_for_wx_main_loop(lambda: len(started) == 2, "queued remote worker")
    assert started == [("first", "standard"), ("second", "fast")]


@pytest.mark.parametrize(
    "listed_model, listed_effort, expected_model, expected_effort", [
        ("supported", "medium", "supported", "medium"),
        ("gpt-5.3-codex-spark", "medium", "gpt-5.3-codex-spark", "medium"),
        ("gpt-5.3-codex-spark", "high", "gpt-5.3-codex-spark", "high"),
        (None, None, "supported", "medium"),
    ],
    ids=["retired-model", "retired-effort", "valid-route", "cold-catalog"],
)
def test_legacy_codex_launch_respects_live_catalog(
    frame, tmp_path, monkeypatch, wait_for_wx, listed_model, listed_effort, expected_model, expected_effort,
):
    trace = tmp_path / "codex-wire.jsonl"
    server = tmp_path / "fake_app_server.py"
    server.write_text("""
import json
from pathlib import Path
import sys

trace = Path(sys.argv[1])
with trace.open("a", encoding="utf-8") as file:
    print(json.dumps({"argv": sys.argv[2:]}), file=file)
for line in sys.stdin:
    request = json.loads(line)
    with trace.open("a", encoding="utf-8") as file:
        print(json.dumps(request), file=file)
    if "id" not in request:
        continue
    action = request["method"]
    result = {}
    if action in {"thread/start", "thread/read", "thread/resume"}:
        result = {"thread": {"id": "thread-fixture", "cwd": str(Path.cwd())}}
    if action == "turn/start":
        result = {"turn": {"id": "turn-fixture"}}
    print(json.dumps({"id": request["id"], "result": result}), flush=True)
""", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.delenv("CODEX_HOME", raising=False)
    monkeypatch.setattr("codex_client.resolve_codex_launch_command",
                        lambda: [sys.executable, "-u", str(server), str(trace)])
    catalog_started = threading.Event()
    catalog_release = threading.Event()
    catalog_reads = []
    def read_catalog(_client):
        catalog_reads.append(True)
        catalog_started.set()
        if not catalog_release.wait(10):
            raise RuntimeError("test catalog not released")
        return {
            "models": [{"model": expected_model,
                        "supportedReasoningEfforts": [{"reasoningEffort": expected_effort}],
                        "defaultReasoningEffort": expected_effort}],
            "modes": [], "default_model": expected_model,
        }
    monkeypatch.setattr("mc_frame_tool_settings.CodexAppServerClient.read_tool_settings_catalog", read_catalog)
    if listed_model:
        frame._apply_codex_settings_catalog({
            "models": [{"model": listed_model,
                        "supportedReasoningEfforts": [{"reasoningEffort": listed_effort}],
                        "defaultReasoningEffort": listed_effort}],
            "modes": [], "default_model": listed_model,
        }, "")
    old = {"id": "legacy-retired", "title": "Old", "model": "codex/gpt-5.3-codex-spark-high"}
    if listed_model == "supported":
        private_home = tmp_path / "private-codex"
        private_home.mkdir()
        old.update(codex_thread_id="thread-fixture", codex_home=str(private_home), native_cwd=str(tmp_path))
    frame.chat_store.upsert_chat(old)
    frame.chat_store.replace_turns(old["id"], [{
        "question": "Prior", "answer_md": "Done", "request_status": "done", "model": old["model"],
    }])
    frame.archived_chats = frame.chat_store.list_chat_summaries()
    runtime = CodexWorkerRuntime(output=io.StringIO())
    finished = threading.Event()

    class Worker:
        def start(self):
            pass

        def start_turn(self, **payload):
            try:
                runtime.handle_message(make_ui_request("request", "start_turn", payload))
                return "actual-codex-launch-probe"
            finally:
                finished.set()

    monkeypatch.setattr(frame, "_get_or_create_codex_client", lambda *_: Worker())
    owner = {"chat_id": old["id"]}
    events = []
    monkeypatch.setattr(frame, "_broadcast_remote_event", events.append)
    try:
        if listed_model:
            assert frame._remote_api_tool_settings_get_ui(owner)[1]["settings"] == {
                "model": expected_model, "effort": expected_effort, "speed": "standard", "mode": "default",
            }
        else:
            for _ in range(2):
                status, response = frame._remote_api_message_ui({**owner, "text": "Continue the old chat"})
                assert (status, response["accepted"], response.get("error")) == (409, False, "tool_catalog_unavailable")
                assert catalog_started.wait(1)
                assert not trace.exists()
                assert not finished.is_set()
                assert len(frame.chat_store.load_chat(old["id"])["turns"]) == 1
            assert len(catalog_reads) == 1
            catalog_release.set()
            wait_for_wx(lambda: frame._remote_api_tool_settings_get_ui(owner)[1].get("status") == "ready",
                        "Codex catalog available for the manual retry")
        assert frame._remote_api_message_ui({**owner, "text": "Continue the old chat"})[0] == 200
        wait_for_wx(finished.is_set, "Codex completes the app-server start request")
        wire = [json.loads(line) for line in trace.read_text(encoding="utf-8").splitlines()]
        argv = wire[0]["argv"]
        overrides = [value for option, value in zip(argv, argv[1:])
                     if option == "-c" and value.startswith(("model=", "model_reasoning_effort="))]
        assert overrides == [f'model="{expected_model}"', f'model_reasoning_effort="{expected_effort}"']
        assert ("image_generation" in argv) == (expected_model == "gpt-5.3-codex-spark")
        if listed_model == "supported":
            read, = [message["params"] for message in wire if message.get("method") == "thread/read"]
            assert read["threadId"] == old["codex_thread_id"]
        turn, = [message["params"] for message in wire if message.get("method") == "turn/start"]
        assert turn.get("model") == expected_model
        assert turn.get("effort") == expected_effort
        fell_back = expected_effort != "high"
        assert any(event.get("type") == "status" and "已不可用" in event.get("text", "")
                   for event in events) == fell_back
    finally:
        catalog_release.set()
        runtime.close()


@pytest.mark.parametrize("change", [
    "inherited", "restored", "retired", "model", "effort", "speed", "mode", "snapshot", "native-config",
])
def test_legacy_codex_followup_uses_effective_settings(frame, monkeypatch, wait_for_wx, change):
    retired = change == "retired"
    route = "codex/gpt-5.3-codex-spark-high"
    model = "supported" if retired else "gpt-5.3-codex-spark"
    effort = "medium" if retired else "high"
    frame._apply_codex_settings_catalog({
        "models": [
            {"model": value, "supportedReasoningEfforts": [
                {"reasoningEffort": level} for level in dict.fromkeys([effort, "medium"])],
             "additionalSpeedTiers": ["fast"], "defaultReasoningEffort": effort}
            for value in dict.fromkeys([model, "supported"])
        ],
        "modes": [{"mode": "plan"}], "default_model": model,
    }, "")
    owner = "old-codex-run"
    assert frame._remote_api_new_chat_ui({"chat_id": owner, "model": route})[0] == 200
    prior = {"question": "Old request", "model": route, "request_status": "running",
             "codex_turn_id": "running-legacy"}
    if change == "snapshot":
        prior["tool_settings"] = {"tool": "codex", "model": model, "effort": effort,
                                  "speed": "standard", "mode": "default"}
    if change == "native-config":
        frame._current_chat_state["codex_user_home"] = True
    frame.active_session_turns.append(prior)
    frame.active_codex_turn_active = True
    frame.active_codex_turn_id = prior["codex_turn_id"]
    frame.active_codex_thread_id = "legacy-thread"
    dispatched = []

    class Worker:
        def start(self):
            pass

        def start_turn(self, **payload):
            dispatched.append(payload)
            return "legacy-followup"

    monkeypatch.setattr(frame, "_get_or_create_codex_client", lambda *_: Worker())
    monkeypatch.setattr(frame, "_request_codex_chat_information", lambda *_: None)
    edits = {
        "model": {"model": "supported"}, "effort": {"effort": "medium"},
        "speed": {"speed": "fast"}, "mode": {"mode": "plan"},
        "restored": {"effort": "medium"}, "snapshot": {"effort": "medium"}, "native-config": {"effort": "high"},
    }
    if change in edits:
        assert frame._remote_api_tool_settings_set_ui({"chat_id": owner, "settings": edits[change]})[0] == 200
    if change in {"restored", "snapshot"}:
        assert frame._remote_api_tool_settings_set_ui({"chat_id": owner, "settings": {"effort": "high"}})[0] == 200
    assert frame._remote_api_message_ui({
        "chat_id": owner, "text": "Wrong owner", "expected_native_turn_id": "ended-legacy",
    })[0] == 409
    assert frame.active_session_turns == [prior]
    assert frame._remote_api_message_ui({
        "chat_id": owner, "text": "Continue", "expected_native_turn_id": "running-legacy",
    })[0] == 200
    followup = frame.active_session_turns[-1]
    if change in {"retired", "model", "effort", "speed", "mode", "native-config"}:
        assert followup["request_status"] == "queued"
        assert {key: followup["tool_settings"][key] for key in edits.get(change, {"model": model})} == edits.get(
            change, {"model": model},
        )
        assert not dispatched
    else:
        wait_for_wx(lambda: dispatched, "Native legacy follow-up uses the running turn")
        assert dispatched[-1]["should_steer"] is True
        assert dispatched[-1]["turn_id"] == "running-legacy"
        assert dispatched[-1]["require_existing_turn"] is True


@pytest.mark.parametrize("speed", ["", "fast"])
def test_old_codex_speed_only_and_native_defaults_in_cold_catalog(frame, monkeypatch, wait_for_wx, speed):
    owner = {"id": "legacy-speed", "title": "Old", "model": DEFAULT_CODEX_MODEL}
    if speed:
        owner["codex_service_tier"] = speed
    frame.chat_store.upsert_chat(owner)
    frame.archived_chats = frame.chat_store.list_chat_summaries()
    reads = []

    def read_catalog(_client):
        reads.append(True)
        if len(reads) == 1:
            raise RuntimeError("Temporary directory failure")
        return {
            "models": [{"model": "available", "additionalSpeedTiers": ["fast"]}],
            "modes": [], "default_model": "available",
        }

    sent = []
    class Worker:
        def start(self):
            pass

        def start_turn(self, **payload):
            sent.append(payload)
            return "legacy-speed-request"

    monkeypatch.setattr(frame, "_get_or_create_codex_client", lambda *_: Worker())
    monkeypatch.setattr("mc_frame_tool_settings.CodexAppServerClient.read_tool_settings_catalog", read_catalog)
    body = {"chat_id": owner["id"], "text": "Continue"}
    if speed:
        status, response = frame._remote_api_message_ui(body)
        assert (status, response["error"]) == (409, "tool_catalog_unavailable")
        wait_for_wx(lambda: frame._codex_settings_catalog_error, "the first directory read failed")
        status, response = frame._remote_api_message_ui(body)
        assert (status, response["error"]) == (409, "tool_catalog_unavailable")
        assert "无法读取" in response["message"]
        assert sent == []
        wait_for_wx(lambda: frame._codex_settings_catalog, "a new directory read can recover")
    assert frame._remote_api_message_ui(body)[0] == 200
    wait_for_wx(lambda: sent, "worker gets one submission")
    assert len(reads) == (2 if speed else 0)
    assert sent[0]["tool_settings"].get("speed", "") == speed


def test_remote_codex_stop_uses_the_running_turn_without_a_catalog(frame, monkeypatch, wait_for_wx):
    route = "codex/gpt-5.4-medium"
    owner = "codex-stop-with-cold-directory"
    directory_requests = []
    monkeypatch.setattr(frame, "_request_codex_settings_catalog", lambda: directory_requests.append(True))
    assert frame._remote_api_new_chat_ui({"chat_id": owner, "model": route})[0] == 200
    frame.active_codex_thread_id = "legacy-thread"
    frame.active_codex_turn_id = "active-turn"
    frame.active_codex_turn_active = True
    frame._current_chat_state.update(codex_terminal_thread="legacy-thread", codex_thread_id="legacy-thread",
                                     codex_turn_id="active-turn", codex_turn_active=True)
    directory_requests.clear()
    interrupts = []

    class Worker:
        def interrupt_turn(self, thread, turn, **scope):
            interrupts.append((thread, turn, scope))

    frame._codex_clients[owner] = Worker()
    assert frame._remote_api_message_ui({
        "chat_id": owner, "text": "/stop", "expected_native_turn_id": "previous-turn",
    })[0] == 409
    assert frame._remote_api_message_ui({
        "chat_id": owner, "text": "/stop", "expected_native_turn_id": "active-turn",
    })[0] == 200
    wait_for_wx(lambda: interrupts, "the original running Codex turn was interrupted")
    assert interrupts == [("legacy-thread", "active-turn", {"chat_id": owner, "model": route})]
    assert directory_requests == []


@pytest.mark.parametrize("catalog_first", [True, False])
def test_codex_toolbar_falls_back_for_route_fields_missing_from_old_turn(frame, monkeypatch, catalog_first):
    monkeypatch.setattr(frame, "_request_codex_settings_catalog", lambda: None)
    catalog = {
        "models": [{"model": "supported", "displayName": "Supported",
                    "supportedReasoningEfforts": [{"reasoningEffort": "medium"}],
                    "defaultReasoningEffort": "medium"}],
        "modes": [{"mode": "plan"}], "default_model": "supported",
    }
    if catalog_first:
        frame._apply_codex_settings_catalog(catalog, "")
    old = {"id": "legacy-mode-only", "title": "Old", "model": "codex/gpt-5.3-codex-spark-high"}
    frame.chat_store.upsert_chat(old)
    frame.chat_store.replace_turns(old["id"], [{
        "question": "Prior", "answer_md": "Done", "request_status": "done", "model": old["model"],
        "tool_settings": {"tool": "codex", "mode": "plan"},
    }])
    frame.archived_chats = frame.chat_store.list_chat_summaries()
    notices = []
    monkeypatch.setattr(frame, "SetStatusText", notices.append)
    assert frame._show_history_chat(old["id"], focus_answer_list=False)
    if not catalog_first:
        frame._apply_codex_settings_catalog(catalog, "")
    settings = frame._pending_tool_settings()
    assert settings["model"] == "supported"
    assert settings["effort"] == "medium"
    assert settings["mode"] == "plan"
    assert frame._desktop_tool_settings_error(settings) == ""
    assert any("已不可用" in notice for notice in notices)
    assert frame._remote_api_tool_settings_get_ui({"chat_id": old["id"]})[1]["settings"] == {
        "model": "supported", "effort": "medium", "mode": "plan", "speed": "standard",
    }


def test_legacy_codex_route_fills_partial_settings_for_toolbar_rpc_and_worker(frame, monkeypatch, wait_for_wx):
    frame._apply_codex_settings_catalog({
        "models": [{"model": "other", "displayName": "Other"}, {
            "model": "gpt-5.4", "displayName": "GPT-5.4",
            "supportedReasoningEfforts": [
                {"reasoningEffort": "low"}, {"reasoningEffort": "medium"},
            ],
            "defaultReasoningEffort": "low", "additionalSpeedTiers": ["fast"],
        }],
        "modes": [{"mode": "plan"}], "default_model": "other",
    }, "")
    old = {
        "id": "legacy-partial", "title": "Old", "model": "codex/gpt-5.4-medium",
        "codex_service_tier": "fast", "chat_tool_settings": {"tool": "codex", "mode": "plan"},
    }
    frame.chat_store.upsert_chat(old)
    frame.chat_store.replace_turns(old["id"], [{
        "question": "Prior", "answer_md": "Done", "request_status": "done", "model": old["model"],
    }])
    frame.archived_chats = frame.chat_store.list_chat_summaries()

    dispatched = []

    class Worker:
        def start(self):
            pass

        def start_turn(self, **payload):
            dispatched.append(payload)
            return "legacy-partial-request"

    monkeypatch.setattr(frame, "_get_or_create_codex_client", lambda *_: Worker())
    owner = {"chat_id": old["id"]}
    expected = {"model": "gpt-5.4", "effort": "medium", "speed": "fast", "mode": "plan"}
    assert frame._remote_api_tool_settings_get_ui(owner)[1]["settings"] == expected
    assert frame._show_history_chat(old["id"], focus_answer_list=False)
    assert frame.model_combo.GetStringSelection() == "GPT-5.4"
    assert frame.reasoning_combo.GetStringSelection() == "中"
    assert frame.codex_speed_combo.GetStringSelection() == "快速"

    assert frame._remote_api_message_ui({**owner, "text": "Continue the legacy chat"})[0] == 200
    wait_for_wx(lambda: dispatched, "Codex worker receives the legacy chat settings")
    assert {key: dispatched[-1]["tool_settings"].get(key) for key in expected} == expected
    assert dispatched[-1]["service_tier"] == "fast"
    assert frame._remote_api_tool_settings_set_ui({**owner, "settings": {"effort": "low"}})[1]["settings"] == {
        **expected, "effort": "low",
    }
    assert frame._remote_api_tool_settings_get_ui(owner)[1]["settings"] == {**expected, "effort": "low"}
    assert frame.reasoning_combo.GetStringSelection() == "低"


def test_cold_legacy_tool_settings_follow_latest_answer_through_partial_save_and_send(frame, monkeypatch):
    frame._apply_codex_settings_catalog({
        "models": [{"model": "sol"}, {"model": "astra",
            "supportedReasoningEfforts": [{"reasoningEffort": "high"}],
            "serviceTiers": [{"id": "flex", "name": "Flex"}]}],
        "modes": [{"mode": "plan"}], "default_model": "sol",
    }, "")
    old = {"id": "old-settings", "model": DEFAULT_CODEX_MODEL, "title": "Old"}
    legacy = {"tool": "codex", "model": "astra", "effort": "high", "speed": "flex", "mode": "plan"}
    frame.chat_store.upsert_chat(old)
    frame.chat_store.replace_turns(old["id"], [
        {"question": "Prior", "answer_md": "Done", "request_status": "done", "tool_settings": legacy},
        {"question": "No preference in this row", "answer_md": "Done", "request_status": "done"},
    ])
    frame.archived_chats = frame.chat_store.list_chat_summaries()
    owner = {"chat_id": old["id"]}
    assert frame._remote_api_tool_settings_get_ui(owner)[1]["settings"] == {
        key: legacy[key] for key in ("model", "effort", "speed", "mode")
    }
    dispatched = []
    monkeypatch.setattr(frame, "_start_codex_worker_for_turn",
                        lambda chat_id, turn_idx, *_args: dispatched.append(frame._find_archived_chat(chat_id)["turns"][turn_idx]))
    assert frame._remote_api_message_ui({**owner, "text": "Legacy settings"})[0] == 200
    assert dispatched[-1]["tool_settings"]["model"] == "astra"
    assert dispatched[-1]["tool_settings"]["speed"] == "flex"
    assert frame._remote_api_tool_settings_set_ui({**owner, "settings": {"mode": "default"}})[1]["settings"] == {
        "model": "astra", "effort": "high", "speed": "flex", "mode": "default",
    }
    assert frame._show_history_chat(old["id"], focus_answer_list=False)
    assert frame.codex_speed_combo.GetStringSelection() == "Flex"


@pytest.mark.parametrize("hydrated", [False, True])
def test_old_chat_without_turn_settings_keeps_tool_defaults(frame, monkeypatch, hydrated):
    frame._apply_codex_settings_catalog({
        "models": [{"model": "sol"}, {"model": "astra",
            "supportedReasoningEfforts": [{"reasoningEffort": "high"}],
            "serviceTiers": [{"id": "flex", "name": "Flex"}]}],
        "modes": [{"mode": "plan"}], "default_model": "sol",
    }, "")
    defaults = {"model": "astra", "effort": "high", "speed": "flex", "mode": "plan"}
    frame.chat_store.set_meta("tool-defaults:codex", json.dumps(defaults))
    old = {"id": "no-turn-settings", "model": DEFAULT_CODEX_MODEL, "title": "Old"}
    frame.chat_store.upsert_chat(old)
    frame.chat_store.replace_turns(old["id"], [
        {"question": "Prior", "answer_md": "Done", "request_status": "done"},
    ])
    frame.archived_chats = [
        frame.chat_store.load_chat(old["id"]) if hydrated else frame.chat_store.load_chat_summary(old["id"])
    ]
    owner = {"chat_id": old["id"]}
    assert frame._remote_api_tool_settings_get_ui(owner)[1]["settings"] == defaults
    sent = []
    monkeypatch.setattr(frame, "_start_codex_worker_for_turn",
                        lambda chat_id, turn_idx, *_: sent.append(frame._find_archived_chat(chat_id)["turns"][turn_idx]))
    assert frame._remote_api_message_ui({**owner, "text": "Before an explicit setting"})[0] == 200
    assert {key: sent[-1]["tool_settings"][key] for key in defaults} == defaults

    changed = dict(defaults, mode="default")
    assert frame._remote_api_tool_settings_set_ui({**owner, "settings": {"mode": "default"}})[1]["settings"] == changed
    assert frame._remote_api_message_ui({**owner, "text": "After a partial change"})[0] == 200
    assert {key: sent[-1]["tool_settings"][key] for key in defaults} == changed


def test_remote_send_waits_for_cold_catalog_and_falls_back_from_stale_inherited_fields(
    frame, monkeypatch, wait_for_wx,
):
    catalog_started = threading.Event()
    release = threading.Event()
    def catalog(_client):
        catalog_started.set()
        if not release.wait(3):
            raise RuntimeError("test catalog blocked")
        return {"models": [{"model": "available", "displayName": "Available",
                "defaultReasoningEffort": "medium",
                "supportedReasoningEfforts": [{"reasoningEffort": "medium"}]}],
                "modes": [], "default_model": "available"}
    monkeypatch.setattr("mc_frame_tool_settings.CodexAppServerClient.read_tool_settings_catalog", catalog)
    frame.chat_store.set_meta("tool-defaults:codex", json.dumps({
        "model": "retired", "effort": "retired", "speed": "fast",
    }))
    owner = {"chat_id": "cold-catalog", "model": DEFAULT_CODEX_MODEL}
    assert frame._remote_api_new_chat_ui(owner)[0] == 200
    dispatched = []
    notices = []
    monkeypatch.setattr(frame, "_broadcast_remote_event", notices.append)
    monkeypatch.setattr(frame, "_start_codex_worker_for_turn",
                        lambda _owner, index, *_args: dispatched.append(frame.active_session_turns[index]))
    status, unavailable = frame._remote_api_message_ui({"chat_id": owner["chat_id"], "text": "One"})
    release.set()
    assert status >= 400
    assert "工具目录" in unavailable["message"]
    assert not dispatched
    assert catalog_started.wait(1)
    wait_for_wx(lambda: frame.model_combo.GetStringSelection() == "Available", "live Codex catalog")
    assert "已改用当前工具目录的默认值" in frame.GetStatusBar().GetStatusText()
    status, effective = frame._remote_api_tool_settings_get_ui(owner)
    assert status == 200 and "已改用当前工具目录的默认值" in effective["message"]
    assert frame._remote_api_message_ui({"chat_id": owner["chat_id"], "text": "One"})[0] == 200
    assert dispatched[0]["tool_settings"]["model"] == "available"
    assert dispatched[0]["tool_settings"]["effort"] == "medium"
    assert dispatched[0]["tool_settings"]["speed"] == "standard"
    assert any(event.get("type") == "status" and event.get("chat_id") == owner["chat_id"]
               and "已改用当前工具目录的默认值" in event.get("text", "") for event in notices)


def test_remote_archived_kimi_preserves_fifo_when_settings_return_to_active_values(
    frame, monkeypatch, wait_for_wx_main_loop,
):
    frame._apply_kimi_settings_catalog({
        "models": [{"model": "example", "display_name": "Kimi Example"}],
        "default_model": "example",
    }, "")
    owner = "remote-kimi-queue"
    model = "kimi/main"
    assert frame._remote_api_new_chat_ui({"chat_id": owner, "model": model})[0] == 200
    monkeypatch.setattr(frame, "_schedule_first_question_auto_title", lambda *_: None)
    started = []

    def start(chat_id, turn_idx, text, model, **_):
        _chat, turns, _is_current = frame._chat_target_for_request(chat_id)
        started.append((text, (turns[turn_idx].get("tool_settings") or {}).get("permission")))

    monkeypatch.setattr(frame, "_run_kimi_turn_worker", start)
    assert frame._remote_api_tool_settings_set_ui({
        "chat_id": owner, "settings": {"permission": "auto"},
    })[0] == 200
    assert frame._remote_api_message_ui({"chat_id": owner, "text": "first"})[0] == 200
    wait_for_wx_main_loop(lambda: len(started) == 1, "first Kimi prompt")
    frame.active_kimi_session_id = "session"
    frame.active_kimi_turn_id = "turn"
    frame.active_kimi_turn_active = True
    frame._current_chat_state.update(kimi_session_id="session", kimi_turn_active=True)
    frame._kimi_active_turns[owner] = {
        "session_id": "session", "turn_id": "turn", "prompt_id": "prompt", "role": "active",
    }
    assert frame._remote_api_new_chat_ui({
        "chat_id": "another-chat", "model": DEFAULT_CODEX_MODEL,
    })[0] == 200

    assert frame._remote_api_tool_settings_set_ui({
        "chat_id": owner, "settings": {"permission": "manual"},
    })[0] == 200
    catalog = frame._kimi_settings_catalog
    frame._kimi_settings_catalog = {}
    monkeypatch.setattr(frame, "_request_kimi_settings_catalog", lambda: None)
    status, rejected = frame._remote_api_message_ui({
        "chat_id": owner, "text": "Do not steer a changed setting", "expected_native_turn_id": "prompt",
    })
    assert status == 409 and "工具目录" in rejected["message"]
    assert len(frame._find_archived_chat(owner)["turns"]) == 1
    frame._kimi_settings_catalog = catalog

    for question, permission in (("second", "manual"), ("third", "auto")):
        assert frame._remote_api_tool_settings_set_ui({
            "chat_id": owner, "settings": {"permission": permission},
        })[0] == 200
        assert frame._remote_api_message_ui({
            "chat_id": owner, "text": question, "expected_native_turn_id": "prompt",
        })[0] == 200

    frame._flush_chat_state_save()
    turns = frame.chat_store.load_chat(owner)["turns"]
    assert [turn["request_status"] for turn in turns] == ["pending", "queued", "queued"]
    assert started == [("first", "auto")]
