import contextlib
import json
import os
from pathlib import Path
import subprocess
import sys
import shutil
import sqlite3
import time
import threading

import wx
import web_chat_worker

import pytest

from chat_store import CHATGPT_WEB_MODEL_ID, ChatStore, V2_MIGRATION_KEY, WebRequestConflict
from test_chat_tool_settings_ui_automation import choose


def send(frame, question):
    frame.input_edit.ChangeValue(question)
    assert frame._on_send_clicked(None)
    deadline = time.monotonic() + 8
    while frame.input_edit.GetValue() and time.monotonic() < deadline:
        wx.Yield()
        time.sleep(.01)
    assert frame.input_edit.GetValue() == "", frame.GetStatusBar().GetStatusText()


def press_alt_a(frame):
    from test_model_session_recovery_ui_automation import native_key_input_batch, native_user32

    user32 = native_user32()
    frame.Show()
    frame.Raise()
    user32.SetForegroundWindow(frame.GetHandle())
    frame.input_edit.SetFocus()
    wx.Yield()
    assert user32.GetForegroundWindow() == frame.GetHandle() and frame.input_edit.HasFocus()
    assert native_key_input_batch([(0x12, 0), (0x41, 0), (0x41, 2), (0x12, 2)], "web Alt+A") == 4


def new_chat(frame):
    button = frame.new_chat_button
    event = wx.CommandEvent(wx.wxEVT_BUTTON, button.GetId())
    event.SetEventObject(button)
    button.GetEventHandler().ProcessEvent(event)
    return frame.active_chat_id


@pytest.mark.parametrize("missing_chrome", [False, True])
def test_unconfigured_preserves_draft(frame, monkeypatch, missing_chrome):
    if missing_chrome:
        monkeypatch.setenv("MC_LOCAL_WEB_CHAT_TEST", "1")

        def unavailable():
            raise RuntimeError("Installed Google Chrome was not found")

        monkeypatch.setattr("web_chat_worker.find_chrome", unavailable)
    else:
        monkeypatch.delenv("MC_LOCAL_WEB_CHAT_TEST", raising=False)
    notices = []
    monkeypatch.setattr(wx, "MessageBox", lambda text, *_: notices.append(text))
    choose(frame.tool_combo, "ChatGPT 网页版")
    owner = new_chat(frame)
    frame.input_edit.SetValue("保留问题")
    assert not frame._on_send_clicked(None)
    expected = "未找到已安装的 Google Chrome" if missing_chrome else "尚未配置获准的页面适配器"
    assert not notices
    assert expected in frame.GetStatusBar().GetStatusText()
    assert expected in frame.model_combo.GetStringSelection()
    assert frame.input_edit.GetValue() == "保留问题"
    assert frame.chat_store.load_chat(owner)["model"] == "chatgpt_web/main"
    assert not frame.chat_store.load_turns(owner)


def test_chrome_answer_history_and_continuation(frame, monkeypatch, wait_for_wx):
    monkeypatch.setenv("MC_LOCAL_WEB_CHAT_TEST", "1")
    notices = []
    monkeypatch.setattr(wx, "MessageBox", lambda text, *_: notices.append(text))
    frame.Show()
    choose(frame.tool_combo, "ChatGPT 网页版")
    choose(frame.model_combo, "本机测试 · 推理")
    choose(frame.reasoning_combo, "高")
    owner = new_chat(frame)
    send(frame, "第一问 <tag>")
    other = new_chat(frame)
    assert other != owner
    frame.input_edit.SetValue("另一聊天草稿")
    frame.input_edit.SetFocus()
    store = ChatStore(frame.chat_store.db_path)
    wait_for_wx(lambda: store.load_turns(owner)[0]["request_status"] == "done", "Chrome result", timeout=50)
    wx.Yield()
    assert frame.active_chat_id == other and frame.input_edit.HasFocus()
    assert frame.input_edit.GetValue() == "另一聊天草稿"
    frame._flush_chat_state_save()
    frame._load_state()
    assert frame._show_history_chat(owner)
    first, = frame._get_view_turns()
    assert first["answer_md"] == "本机网页测试 [thinking/high] 第一问 <tag>"
    assert first["confirmed_web_settings"] == {"model": "thinking", "effort": "high"}
    row = next(i for i, item in enumerate(frame.answer_meta) if item[0] == "answer")
    frame.answer_list.SetSelection(row)
    payload = frame._selected_answer_viewer_payload()
    assert payload.answer_md == first["answer_md"]
    assert payload.turn_id == store.canonical_turn_id(owner, legacy_turn_index=0)
    shown = []

    def read_detail():
        dialog = frame._active_answer_text_viewer
        shown.append(dialog.text_ctrl.GetValue())
        dialog.EndModal(wx.ID_OK)

    wx.CallAfter(read_detail)
    assert frame._open_selected_answer_text_viewer()
    assert "本机网页测试 [thinking/high] 第一问" in shown[0]
    send(frame, "第二问")
    wait_for_wx(lambda: len(store.load_turns(owner)) == 2 and
                store.load_turns(owner)[1]["request_status"] == "done", "continued Chrome answer", timeout=50)
    second = store.load_turns(owner)[1]
    assert second["web_session"]["id"] == first["web_session"]["id"]
    assert second["answer_md"] == "本机网页测试 [thinking/high] 第二问；上轮：第一问 <tag>"
    assert not store.load_turns(other)
    assert not notices


def test_unknown_reopen_never_redispatches(frame, monkeypatch):
    monkeypatch.setenv("MC_LOCAL_WEB_CHAT_TEST", "1")
    choose(frame.tool_combo, "ChatGPT 网页版")
    owner = new_chat(frame)
    receipt = frame.chat_store.admit_chatgpt_web_request(
        chat_id=owner, revision=1, device_id="mc-desktop", client_send_id="uncertain",
        text="未确认", settings={"model": "basic", "effort": "low"}, desktop=True)
    frame._show_admitted_web_turn(receipt)
    frame._flush_chat_state_save()
    launches = []
    monkeypatch.setattr("web_chat_worker.DesktopWebWorker.submit", lambda *args: launches.append(args))
    frame._load_state()
    wx.Yield()
    assert any("结果待确认" in row for row in frame.answer_list.GetStrings())
    assert not launches
    peer = ChatStore(frame.chat_store.db_path)
    assert peer.load_turns(owner)[0]["request_status"] == "unknown"
    with pytest.raises(WebRequestConflict, match="上轮"):
        peer.admit_chatgpt_web_request(chat_id=owner, revision=1, device_id="mc-desktop",
                                       client_send_id="different", text="再问", desktop=True,
                                       settings={"model": "basic", "effort": "low"})


def test_store_fences_duplicate_misattributed_and_retired_results(tmp_path):
    store = ChatStore(tmp_path / "web.db")
    store.initialize()
    store.set_meta(V2_MIGRATION_KEY, "enable-v2")
    store.upsert_chat({"id": "owner", "model": CHATGPT_WEB_MODEL_ID})
    settings = {"model": "thinking", "effort": "high"}
    request = dict(chat_id="owner", revision=1, device_id="mc-desktop",
                   client_send_id="first", text="hello", settings=settings, desktop=True)
    receipt = store.admit_chatgpt_web_request(**request)
    result = dict(receipt, answer="from page", settings=settings,
                  session={"id": "remote", "owner": "owner", "revision": 1, "last": "hello"})
    peer = ChatStore(store.db_path)
    for field in ("chat_id", "revision", "turn_id", "turn_index", "device_id", "client_send_id"):
        assert not peer.complete_desktop_web(receipt, dict(result, **{field: "wrong"}))
    assert not peer.complete_desktop_web(receipt, dict(result, settings={"model": "basic", "effort": "low"}))
    stale = peer.load_turns("owner")
    forged = dict(stale[0], answer_md="forged", request_status="done", answer_at=1,
                  web_session=result["session"], confirmed_web_settings=settings)
    for save in (peer.replace_turns, peer.replace_turns_from):
        save("owner", [forged], snapshot_revision=1)
        assert peer.load_turns("owner") == stale
    assert peer.complete_desktop_web(receipt, result)
    timestamp = peer.load_turns("owner")[0]["answer_at"]
    assert timestamp > stale[0]["created_at"]
    peer.replace_turns("owner", stale)
    assert peer.load_turns("owner")[0]["web_session"] == result["session"]
    assert peer.load_turns("owner")[0]["answer_at"] == timestamp
    assert not peer.complete_desktop_web(receipt, dict(result, answer="duplicate"))
    second = peer.admit_chatgpt_web_request(**dict(request, client_send_id="second"))
    assert second["session"] == result["session"]
    replay = store.admit_chatgpt_web_request(**dict(request, client_send_id="second"))
    assert replay == second
    before = store.load_turns("owner")
    forged_suffix = dict(before[1], request_status="done", answer_md="forged second",
                         confirmed_web_settings=settings, web_session=result["session"], answer_at=2)
    peer.replace_turns_from("owner", [forged_suffix], start_index=1, snapshot_revision=1)
    assert store.load_turns("owner") == before
    mismatched = dict(result, **replay)
    mismatched["session"] = dict(second["session"], id="another-page-session")
    assert not peer.complete_desktop_web(replay, mismatched)
    assert not peer.complete_desktop_web(dict(replay, session=None), mismatched)
    assert not peer.complete_desktop_web(dict(replay, session=mismatched["session"]), mismatched)
    assert peer.load_turns("owner")[1]["request_status"] == "unknown"
    clear = store.begin_clear_operation("owner", idempotency_key="retire")
    with pytest.raises(WebRequestConflict):
        store.admit_chatgpt_web_request(**dict(request, revision=clear["revision"], desktop=False))
    fresh = store.admit_chatgpt_web_request(**dict(request, revision=clear["revision"]))
    assert fresh["turn_index"] == 0 and fresh["turn_id"] != receipt["turn_id"]
    assert not peer.complete_desktop_web(second, dict(result, **second))
    assert not peer.complete_desktop_web(receipt, result)
    current, = store.load_turns("owner")
    assert current["revision"] == clear["revision"] and current["answer_md"] == ""


def test_rc_catalog_and_settings_exclude_local_fixture(frame, monkeypatch):
    monkeypatch.setenv("MC_LOCAL_WEB_CHAT_TEST", "1")
    choose(frame.tool_combo, "ChatGPT 网页版")
    owner = new_chat(frame)
    status, body = frame._remote_api_model_list_ui()
    assert status == 200
    assert CHATGPT_WEB_MODEL_ID not in {item["id"] for item in body["models"]}
    target = {"chat_id": owner, "tool": "chatgpt_web"}
    for response in (frame._remote_api_tool_settings_get_ui(target),
                     frame._remote_api_tool_settings_set_ui(dict(target, settings={"model": "thinking"}))):
        assert response == (400, {"accepted": False, "message": "当前聊天不支持所请求的工具"})

    status, _ = frame._remote_api_message_ui({
        **target, "model": CHATGPT_WEB_MODEL_ID, "text": "phone", "revision": 1, "device_id": "phone",
        "client_send_id": "rc-first", "tool_settings": {"model": "basic", "effort": "low"},
    })
    assert status == 409
    assert not frame.chat_store.load_turns(owner)
    status, remote = frame._remote_api_new_chat_ui({"chat_id": "rc-origin", "model": CHATGPT_WEB_MODEL_ID})
    assert status == 200
    status, receipt = frame._remote_api_message_ui({
        "chat_id": remote["chat_id"], "model": CHATGPT_WEB_MODEL_ID, "text": "remote",
        "revision": 1, "device_id": "phone", "client_send_id": "rc-first",
        "tool_settings": {"model": "basic", "effort": "low"},
    })
    assert status == 200 and receipt["turn_index"] == 0
    assert frame.chat_store.load_turns(remote["chat_id"])[0]["request_status"] == "queued"


@pytest.mark.parametrize("failure", ["worker", "thread", "missing_launcher", "bootstrap_exit"])
def test_start_failure_preserves_retry(frame, monkeypatch, wait_for_wx, failure, tmp_path):
    monkeypatch.setenv("MC_LOCAL_WEB_CHAT_TEST", "1")
    choose(frame.tool_combo, "ChatGPT 网页版")
    owner = new_chat(frame)
    frame.Show()
    frame.input_edit.SetFocus()
    frame.input_edit.ChangeValue("可重试")
    with monkeypatch.context() as patch:
        def fail(*args, **kwargs):
            raise OSError("could not start")

        if failure == "bootstrap_exit":
            (tmp_path / "worker_launcher.py").write_text("raise SystemExit(23)")
            patch.setattr(web_chat_worker, "ROOT", tmp_path)
        elif failure == "missing_launcher":
            patch.setattr(web_chat_worker, "ROOT", tmp_path)
        elif failure == "worker":
            patch.setattr(web_chat_worker, "start_windows_process", fail)
        else:
            start = threading.Thread.start

            def start_thread(thread):
                if thread.name == "mc-desktop-web":
                    fail()
                return start(thread)

            patch.setattr(threading.Thread, "start", start_thread)
        if failure == "bootstrap_exit":
            assert frame._on_send_clicked(None)
            wait_for_wx(lambda: not frame._desktop_web_preparations, "exited worker")
            assert "未就绪" in frame.GetStatusBar().GetStatusText()
            assert frame.input_edit.HasFocus()
        else:
            assert not frame._on_send_clicked(None)
        assert frame.input_edit.GetValue() == "可重试"
        assert not frame.chat_store.load_turns(owner)
    send(frame, "可重试")
    wait_for_wx(lambda: frame.chat_store.load_turns(owner)[0]["request_status"] == "done", "retry", timeout=50)


@pytest.mark.parametrize("retired", ["model", "effort", "both"])
def test_invalid_archived_settings_require_selection(frame, monkeypatch, wait_for_wx, retired):
    monkeypatch.setenv("MC_LOCAL_WEB_CHAT_TEST", "1")
    choose(frame.tool_combo, "ChatGPT 网页版")
    owner = new_chat(frame)
    new_chat(frame)
    chat = frame._find_archived_chat(owner)
    chat["chat_tool_settings"] = {
        "tool": "chatgpt_web", "model": "retired" if retired in ("model", "both") else "basic",
        "effort": "retired" if retired in ("effort", "both") else "high",
    }
    frame.chat_store.upsert_chat(chat)
    assert frame._show_history_chat(owner)
    frame.input_edit.ChangeValue("原档位")
    assert not frame._on_send_clicked(None)
    assert frame.input_edit.GetValue() == "原档位"
    assert "重新选择" in frame.GetStatusBar().GetStatusText()
    assert not frame.chat_store.load_turns(owner)
    if retired in ("model", "both"):
        choose(frame.model_combo, "本机测试 · 基础")
    if retired == "both":
        assert not frame._on_send_clicked(None)
        assert not frame.chat_store.load_turns(owner)
    if retired == "model":
        assert frame.reasoning_combo.GetStringSelection() == "高"
    else:
        choose(frame.reasoning_combo, "高")
    send(frame, "确认新档位")
    wait_for_wx(lambda: frame.chat_store.load_turns(owner)[0]["request_status"] == "done", "confirmed", timeout=50)
    assert frame.chat_store.load_turns(owner)[0]["confirmed_web_settings"]["effort"] == "high"


def test_current_list_refresh_after_locked_completion_and_alt_a(frame, monkeypatch, wait_for_wx, wait_for_wx_main_loop):
    monkeypatch.setenv("MC_LOCAL_WEB_CHAT_TEST", "1")
    frame.Show()
    frame.Raise()
    choose(frame.tool_combo, "ChatGPT 网页版")
    owner = new_chat(frame)
    store = frame.chat_store
    completing = threading.Event()
    locked = threading.Event()
    submit = web_chat_worker.DesktopWebWorker.submit
    external = []

    def before_save(worker, receipt, question, settings):
        external.append(question)
        result = submit(worker, receipt, question, settings)
        if len(external) == 1:
            completing.set()
            assert locked.wait(10)
        return result

    monkeypatch.setattr(web_chat_worker.DesktopWebWorker, "submit", before_save)
    send(frame, "列表原位刷新")
    frame.input_edit.SetFocus()
    selection = next(i for i, item in enumerate(frame.answer_meta) if item[0] == "question")
    frame.answer_list.SetSelection(selection)
    selected = frame.answer_meta[selection]
    wait_for_wx(completing.is_set, "Chrome output", timeout=50)
    with sqlite3.connect(store.db_path) as writer:
        writer.execute("BEGIN IMMEDIATE")
        locked.set()
        # Hold past the first bounded SQLite attempt.
        threading.Event().wait(1)
    load_page = store.load_turns_page
    raced = []

    def competing_page(*args, **kwargs):
        total, page = load_page(*args, **kwargs)
        if not raced and page and page[0]["request_status"] == "done":
            raced.append(True)
            return total + 1, page
        return total, page

    monkeypatch.setattr(store, "load_turns_page", competing_page)
    wait_for_wx_main_loop(lambda: any("本机网页测试 [" in row for row in frame.answer_list.GetStrings()),
                          "visible result")
    assert raced and frame.input_edit.HasFocus()
    assert frame.answer_meta[frame.answer_list.GetSelection()] == selected
    assert external == ["列表原位刷新"]
    press_alt_a(frame)
    wait_for_wx_main_loop(lambda: store.get_clear_reconciliation_authority(owner)["revision"] == 2 and
                          not frame._clear_pending_for(owner), "Alt+A clear")
    assert store.get_clear_reconciliation_authority(owner)["clear_operation"]["state"] == "completed_clear_only"
    assert not store.load_turns(owner) and external == ["列表原位刷新"]
    send(frame, "手动重问")
    wait_for_wx(lambda: store.load_turns(owner)[0]["request_status"] == "done", "manual result", timeout=50)
    assert external == ["列表原位刷新", "手动重问"]
    assert store.load_turns(owner)[0]["revision"] == 2

@pytest.mark.parametrize("stop", ["close", "terminate"])
def test_real_host_reclaims_worker_and_chrome_on_restart(tmp_path, stop, monkeypatch):
    from test_codex_app_server_process_windows import ProcessHandle
    root = Path(__file__).resolve().parents[1]
    fixtures = root / "tests" / "fixtures"
    monkeypatch.setenv("MC_LOCAL_WEB_CHAT_TEST", "1")
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join(map(str, (root, root / "tests"))))
    # Delay only this private copy of the local page so both processes are live at shutdown.
    page = (fixtures / "local_web_chat.html").read_text(encoding="utf-8")
    page = page.replace('field("send").onclick = () => {',
                        'field("send").onclick = () => { const end = Date.now()+30000; while(Date.now()<end) {}')
    (tmp_path / "slow.html").write_text(page, encoding="utf-8")
    shutil.copyfile(fixtures / "local_web_chat_host.py", tmp_path / "worker_launcher.py")
    cmd = [sys.executable, str(fixtures / "local_web_chat_host.py"), str(tmp_path)]
    with contextlib.ExitStack() as cleanup:
        host = subprocess.Popen([*cmd, "submit"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                creationflags=subprocess.CREATE_NO_WINDOW)
        cleanup.callback(host.kill)
        deadline = time.monotonic() + 20
        while not all((tmp_path / name).exists() for name in ("chrome", "owner.json", "workers")):
            if host.poll() is not None:
                pytest.fail(host.stdout.read().decode(errors="replace"))
            assert time.monotonic() < deadline
            time.sleep(.03)
        owner = json.loads((tmp_path / "owner.json").read_text())
        handles = []
        for pid in (owner["host"], int((tmp_path / "workers").read_text()), int((tmp_path / "chrome").read_text())):
            handle = ProcessHandle(pid)
            cleanup.callback(handle.cleanup)
            assert not handle.exited()
            handles.append(handle)
        if stop == "terminate":
            assert handles[0].api.TerminateProcess(handles[0].handle, 19)
        else:
            (tmp_path / "close").touch()
        assert all(handle.exited(12) for handle in handles)
        if stop == "close":
            assert host.wait(timeout=5) == 0
        subprocess.run([*cmd, "restart"], check=True, timeout=25, capture_output=True,
                       creationflags=subprocess.CREATE_NO_WINDOW)
        assert json.loads((tmp_path / "reopened.json").read_text()) == ["unknown"]
        assert len((tmp_path / "workers").read_text().splitlines()) == 1

@pytest.mark.parametrize("action", ["edit", "switch"])
def test_bootstrap_leaves_new_draft_and_owner_untouched(frame, wait_for_wx, monkeypatch, action):
    monkeypatch.setenv("MC_LOCAL_WEB_CHAT_TEST", "1")
    choose(frame.tool_combo, "ChatGPT 网页版")
    owner = new_chat(frame)
    acknowledged = threading.Event()
    release = threading.Event()
    wait = web_chat_worker.DesktopWebWorker.wait_ready

    def slow_ready(worker):
        result = wait(worker)
        acknowledged.set()
        assert release.wait(5)
        return result

    monkeypatch.setattr(web_chat_worker.DesktopWebWorker, "wait_ready", slow_ready)
    frame.input_edit.ChangeValue("最初的草稿")
    assert frame._on_send_clicked(None)
    wait_for_wx(acknowledged.is_set, "handshake without blocking wx")
    assert not frame._on_send_clicked(None)
    assert len(frame._desktop_web_workers) == 1
    if action == "switch":
        assert new_chat(frame) != owner
    frame.input_edit.ChangeValue("新的草稿")
    release.set()
    wait_for_wx(lambda: not frame._desktop_web_workers, "cancel changed submission")
    assert not frame.chat_store.load_turns(owner)
    assert frame.input_edit.GetValue() == "新的草稿"


def test_desktop_alt_a_clears_remote_owned_web_history(frame, monkeypatch, wait_for_wx_main_loop):
    monkeypatch.setenv("MC_LOCAL_WEB_CHAT_TEST", "1")
    frame.Show()
    frame.Raise()
    status, chat = frame._remote_api_new_chat_ui({"chat_id": "remote-clear", "model": CHATGPT_WEB_MODEL_ID})
    assert status == 200
    owner = chat["chat_id"]
    def queue(revision):
        status, _ = frame._remote_api_message_ui({
            "chat_id": owner, "model": CHATGPT_WEB_MODEL_ID, "text": "remote",
            "revision": revision, "device_id": "phone", "client_send_id": "rc",
            "tool_settings": {"model": "basic", "effort": "low"},
        })
        assert status == 200

    queue(1)
    frame.input_edit.SetFocus()
    press_alt_a(frame)
    store = frame.chat_store
    wait_for_wx_main_loop(lambda: store.get_clear_reconciliation_authority(owner)["revision"] == 2
                          and not frame._clear_pending_for(owner), "remote history clear")
    assert store.get_clear_reconciliation_authority(owner)["clear_operation"]["state"] == "completed_clear_only"
    assert not store.load_turns(owner)
    queue(2)
    assert store.begin_clear_operation(owner, idempotency_key="remote-clear")["state"] == "clear_acknowledged"
