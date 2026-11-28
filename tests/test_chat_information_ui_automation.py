import ctypes
import threading
import time
from datetime import datetime, timezone
from types import SimpleNamespace

import chat_information
import main
import pytest


_REAL_CODEX_INFORMATION_REQUEST = main.ChatFrame._request_codex_chat_information
_REAL_KIMI_INFORMATION_REQUEST = main.ChatFrame._request_kimi_chat_information
_REAL_KIMI_QUOTA_REQUEST = main.ChatFrame._request_kimi_quota


def test_chat_information_menu_name_retains_alt_y_and_opens_dialog(frame, wx_app):
    frame.Show()
    frame.view_mode = "active"
    frame.selected_model = "codex/main"
    frame.active_chat_id = frame.current_chat_id = "menu-owner"
    frame._current_chat_state = {"id": "menu-owner", "model": "codex/main"}
    frame._on_chat_information_menu_open(SimpleNamespace(Skip=lambda: None))
    item = frame.GetMenuBar().FindItemById(int(frame._chat_information_menu_id))
    assert item.GetItemLabel() == "聊天信息\tAlt+Y"
    accelerator = item.GetAccel()
    assert accelerator.GetFlags() & main.wx.ACCEL_ALT
    assert accelerator.GetKeyCode() == ord("Y")
    event = main.wx.CommandEvent(main.wx.EVT_MENU.typeId, int(frame._chat_information_menu_id))
    frame.ProcessWindowEvent(event)
    wx_app.Yield()
    assert frame._chat_information_dialog.GetTitle() == "聊天信息"
    frame._chat_information_dialog.Close()
    wx_app.Yield()


def _scoped_information_fixture(frame, monkeypatch, model="codex/main"):
    desktop = {"id": "desktop-b", "model": "codex/main", "codex_thread_id": "thread-b"}
    target = {"id": "phone-a", "model": model, "codex_thread_id": "thread-a", "kimi_session_id": "session-a"}
    frame._current_chat_state = desktop
    frame.active_chat_id = frame.current_chat_id = "desktop-b"
    monkeypatch.setattr(frame, "_find_archived_chat", lambda key: target if key == "phone-a" else None)
    published = []
    monkeypatch.setattr(frame, "_publish_remote_nats_event", published.append)
    reads = []
    ready = threading.Event()
    class Client:
        def start(self):
            pass
        def read_chat_information(self, **kwargs):
            reads.append(kwargs)
            ready.set()
    monkeypatch.setattr(frame, "_get_or_create_codex_client", lambda *_: Client())
    return desktop, target, published, reads, ready


def _information_command(frame, *, context_only=False, release=False, generation=1):
    return frame._remote_api_chat_information_ui({"type": "chat_information", "chat_id": "phone-a",
        "body": {"subscription_id": "phone-page", "generation": generation,
                 "context_only": context_only, "release": release}})


def test_long_agy_history_shares_one_background_summary_between_information_and_pages(
    frame, monkeypatch, wait_for_wx,
):
    import agy_information

    _, target, published, _, _ = _scoped_information_fixture(frame, monkeypatch, "agy/main")
    target.update(agy_session_id="agy-session-a", agy_native_owner="native-owner-a")
    owner = ["agy-session-a", "native-owner-a", None, None]
    target["turns"] = [
        {"model": "agy/main", "request_status": "done", "question": f"Question {index}",
         "agy_usage_owner": owner, "agy_prompt_usage": {"totalTokens": 5}}
        for index in range(100)
    ]
    measurements = agy_information._agy_session_measurements
    calls = []
    started, release = threading.Event(), threading.Event()

    def held_measurements(chat, turns):
        if len(turns) == 100:
            calls.append(threading.current_thread())
            started.set()
            if threading.current_thread() is not threading.main_thread():
                release.wait(4)
        return measurements(chat, turns)

    monkeypatch.setattr(agy_information, "_agy_session_measurements", held_measurements)
    try:
        status, pending = _information_command(frame, context_only=True)
        assert status == 200 and pending["session_total_tokens"] is None
        assert started.wait(1)
        for before in (100, 99):
            status, page = frame._remote_api_history_read_ui({"chat_id": target["id"], "limit": 1,
                                                              "before_turn_index": before})
            assert status == 200 and len(page["chat"]["turns"]) == 1
            assert page["chat"]["session_usage"]["tokens"] is None
    finally:
        release.set()
    wait_for_wx(lambda: any(event.get("session_total_tokens") == 500 for event in published),
                "background AGY summary")
    assert _information_command(frame, context_only=True)[1]["session_total_tokens"] == 500
    assert len(calls) == 1 and calls[0] is not threading.main_thread()


def test_repeated_cold_agy_information_reads_use_in_memory_clear_revision(frame, monkeypatch, wait_for_wx):
    _, target, published, _, _ = _scoped_information_fixture(frame, monkeypatch, "agy/main")
    target.update(agy_session_id="agy-session-a", agy_native_owner="native-owner-a", revision=3)
    frame.chat_store.upsert_chat(target)
    frame.chat_store.replace_turns(target["id"], [
        {"model": "agy/main", "question": "Archived prompt", "request_status": "done",
         "agy_usage_owner": ["agy-session-a", "native-owner-a", None, None],
         "agy_prompt_usage": {"totalTokens": 45}},
    ])
    assert _information_command(frame, context_only=True)[0] == 200
    wait_for_wx(lambda: any(event.get("session_total_tokens") == 45 for event in published),
                "initial cold AGY summary")

    reads = []
    authority = frame.chat_store.get_clear_reconciliation_authority

    def counted_authority(owner):
        reads.append(owner)
        return authority(owner)

    monkeypatch.setattr(frame.chat_store, "get_clear_reconciliation_authority", counted_authority)
    for _ in range(2):
        assert _information_command(frame, context_only=True)[1]["session_total_tokens"] == 45
    assert reads == []


def test_mobile_agy_information_refreshes_quota_without_desktop_dialog(frame, monkeypatch, wait_for_wx):
    import agy_information
    import mc_frame_chat_information

    desktop, target, published, _, _ = _scoped_information_fixture(frame, monkeypatch, "agy/main")
    target.update(agy_session_id="agy-session-a", agy_native_owner="native-owner-a",
                  native_account="private-account", native_identity="private-native-identity")
    turn = {"model": "agy/main", "session_id": "agy-session-a", "request_status": "done",
            "agy_usage_owner": ["agy-session-a", "native-owner-a", "private-account", "private-native-identity"],
            "agy_context_tokens": [145, 2048], "agy_prompt_usage": {"totalTokens": 12345}}
    target["turns"] = [turn]
    clock = SimpleNamespace(now=100)
    monkeypatch.setattr(agy_information, "time", SimpleNamespace(monotonic=lambda: clock.now))
    reads = []

    def read_quota():
        reads.append(clock.now)
        return "", {"Gemini 周限额": ("93%" if clock.now == 100 else "94%", None)}, clock.now

    monkeypatch.setattr(mc_frame_chat_information, "read_agy_quota", read_quota)
    monkeypatch.setattr(mc_frame_chat_information, "read_agy_quota_account", lambda: "same-login")

    def information_events():
        return [event for event in published if event["type"] == "chat_information_changed"]

    status, snapshot = _information_command(frame)
    assert status == 200, snapshot
    assert snapshot["detail_rows"] == [
        "当前上下文：已用 7.1%（145 / 2048 token）", "会话累计 token：12345",
        "当前缓存命中：暂不可用", "累计缓存命中：暂不可用", "Gemini 周限额：查询中",
        "Gemini 5 小时限额：查询中", "Claude 和 GPT 共用周限额：查询中",
        "Claude 和 GPT 共用 5 小时限额：查询中",
    ]
    assert snapshot["session_total_tokens"] == 12345
    assert snapshot["identity"][:3] == ["phone-a", "agy/main", "agy-session-a"]
    assert len(snapshot["identity"][3]) == 64 and "private-account" not in str(snapshot)
    wait_for_wx(lambda: bool(information_events()), "mobile AGY quota push")
    first = information_events()[-1]
    assert first["detail_rows"][4] == "Gemini 周限额：剩余 93%，重置时间暂不可用"
    assert first["subscription_id"] == "phone-page" and first["generation"] == 1
    assert first["revision"] > snapshot["revision"]
    assert reads == [100]

    clock.now += 60
    assert _information_command(frame, context_only=True)[1]["detail_rows"][4] == "Gemini 周限额：已过期"
    assert reads == [100]
    assert _information_command(frame)[0] == 200
    wait_for_wx(lambda: "剩余 94%" in information_events()[-1]["detail_rows"][4], "refreshed mobile AGY quota")
    assert reads == [100, 160]
    assert frame._current_chat_state is desktop and frame._chat_information_dialog is None


def test_same_pair_agy_login_change_replaces_pending_and_cached_quota(frame, monkeypatch, wait_for_wx):
    import mc_frame_chat_information

    _, target, published, _, _ = _scoped_information_fixture(frame, monkeypatch, "agy/main")
    target.update(agy_session_id="historical-session", agy_native_owner="historical-owner",
                  native_account="historical-account")
    local = SimpleNamespace(account="first-account")
    monkeypatch.setattr(mc_frame_chat_information, "read_agy_quota_account", lambda: local.account, raising=False)
    first_started = threading.Event()
    release_first = threading.Event()
    first_finished = threading.Event()
    reads = []

    def read_quota():
        account = local.account
        reads.append(account)
        remaining = {"first-account": "91%", "second-account": "92%", "third-account": "93%"}[account]
        if account == "first-account":
            first_started.set()
            release_first.wait(6)
            first_finished.set()
        return "", {"Gemini 周限额": (remaining, None)}, time.monotonic()

    monkeypatch.setattr(mc_frame_chat_information, "read_agy_quota", read_quota)
    def observed(remaining):
        return any(event.get("type") == "chat_information_changed"
                   and remaining in event["detail_rows"][4] for event in published)
    try:
        assert _information_command(frame)[0] == 200
        wait_for_wx(first_started.is_set, "first login quota request")
        local.account = "second-account"
        assert _information_command(frame)[0] == 200
        wait_for_wx(lambda: observed("92%"), "new login quota alongside older request")
        release_first.set()
        wait_for_wx(first_finished.is_set, "older login quota returned")
        local.account = "third-account"
        fresh = _information_command(frame)[1]
        assert "92%" not in fresh["detail_rows"][4]
        wait_for_wx(lambda: observed("93%"), "new login quota despite fresh older cache")
        assert not observed("91%")
        assert reads == ["first-account", "second-account", "third-account"]
    finally:
        release_first.set()


def test_mobile_information_reads_archived_owner_without_switching_desktop(frame, monkeypatch):
    desktop, target, published, reads, ready = _scoped_information_fixture(frame, monkeypatch)
    status, snapshot = _information_command(frame)
    assert status == 200 and snapshot["detail_rows"] == frame._chat_information_rows(target, "codex/main")
    assert len(snapshot["detail_rows"]) == 6 and len(snapshot["rows"]) == 4 and ready.wait(2)
    read = reads[0]
    payload = dict(read, native_usage={"session_total_tokens": 700,
        "context_usage": {"source": "codex", "used_tokens": 100, "context_window": 1000},
        "observed_at": "2026-10-02T01:00:00Z"}, context_only=True)
    frame._information_subscriptions().apply_codex("phone-a", {}, payload)
    assert target["codex_session_total_tokens"] == 700
    assert frame._current_chat_state is desktop and frame._chat_information_dialog is None
    assert published[-1]["detail_rows"] == frame._chat_information_rows(target, "codex/main")
    revision = published[-1]["revision"]
    count = len(published)
    frame._refresh_chat_information(target)
    assert len(published) == count and published[-1]["revision"] == revision


@pytest.mark.parametrize("failed", [False, True])
def test_mobile_information_coalesces_full_after_context_success_or_failure(frame, monkeypatch, failed):
    _, target, _, reads, ready = _scoped_information_fixture(frame, monkeypatch)
    _information_command(frame, context_only=True)
    assert ready.wait(2)
    ready.clear()
    _information_command(frame)
    assert len(reads) == 1
    first = reads[0]
    frame._information_subscriptions().apply_codex("phone-a", {}, dict(first, usage_error=failed))
    assert ready.wait(2) and len(reads) == 2 and reads[1]["context_only"] is False
    _information_command(frame, release=True)
    frame._information_subscriptions().apply_codex("phone-a", {}, dict(reads[1],
        native_usage={"session_total_tokens": 99999}))
    assert target.get("codex_session_total_tokens") != 99999
    frame._request_codex_chat_information(target, "codex/main")
    assert len(reads) == 2


def test_mobile_information_rejects_old_native_owner_and_expired_subscription(frame, monkeypatch):
    _, target, published, reads, ready = _scoped_information_fixture(frame, monkeypatch)
    _information_command(frame, context_only=True)
    assert ready.wait(2)
    target["codex_thread_id"] = "new-thread"
    target["codex_context_generation"] = 3
    frame._information_subscriptions().apply_codex("phone-a", {}, dict(reads[0],
        native_usage={"session_total_tokens": 99999}))
    assert target.get("codex_session_total_tokens") != 99999
    assert published[-1]["identity"][2] == "new-thread" and published[-1]["owner_generation"] == 3
    subscriptions = frame._information_subscriptions()
    subscriptions.subscriptions["phone-page"]["touched"] -= 121
    frame._refresh_chat_information(target)
    assert not subscriptions.subscriptions


def test_mobile_information_preserves_adopted_desktop_read_after_window_close(frame, wx_app, monkeypatch):
    _, target, _, reads, ready = _scoped_information_fixture(frame, monkeypatch)
    frame._current_chat_state = target
    frame.active_chat_id = frame.current_chat_id = "phone-a"
    monkeypatch.setattr(frame, "_request_codex_chat_information", lambda *_a, **_k: None)
    assert frame._show_chat_information()
    identity = frame._chat_information_identity(target, "codex/main")
    frame._chat_information_request = (None, 72, identity)
    frame._codex_information_started = time.monotonic()
    frame._codex_information_context_only = True
    frame._codex_information_revision = 0
    _information_command(frame)
    frame._chat_information_dialog.Close()
    wx_app.Yield()
    assert frame._chat_information_dialog is None
    frame._information_subscriptions().apply_codex("phone-a", {}, {
        "identity": list(identity), "generation": 72, "context_only": True,
        "native_usage": {"session_total_tokens": 17}})
    assert target["codex_session_total_tokens"] == 17
    assert ready.wait(2) and reads[0]["context_only"] is False


def test_mobile_kimi_without_session_still_reads_quota(frame, wx_app, monkeypatch):
    monkeypatch.setattr(main.ChatFrame, "_request_kimi_quota", _REAL_KIMI_QUOTA_REQUEST)
    desktop, target, published, _, _ = _scoped_information_fixture(frame, monkeypatch, "kimi/main")
    target["kimi_session_id"] = ""
    calls = []
    class Client:
        def start(self):
            calls.append("start")
        def get_auth(self):
            calls.append("auth")
            return {}
    monkeypatch.setattr(frame, "_ensure_kimi_client", lambda: Client())
    _information_command(frame)
    deadline = time.monotonic() + 2
    while frame._information_subscriptions().requests and time.monotonic() < deadline:
        wx_app.Yield()
        time.sleep(.01)
    assert calls == ["start", "auth"]
    assert not frame._information_subscriptions().requests
    assert "此登录方式不适用" in published[-1]["detail_rows"][4]
    assert published[-1]["rows"][2] == published[-1]["detail_rows"][4]
    assert frame._current_chat_state is desktop and frame._chat_information_dialog is None


@pytest.mark.parametrize("failed", [False, True])
def test_mobile_kimi_context_full_merge_survives_status_failure(frame, monkeypatch, failed):
    monkeypatch.setattr(main.ChatFrame, "_request_kimi_chat_information", _REAL_KIMI_INFORMATION_REQUEST)
    monkeypatch.setattr(main.ChatFrame, "_request_kimi_quota", _REAL_KIMI_QUOTA_REQUEST)
    _, target, _, _, _ = _scoped_information_fixture(frame, monkeypatch, "kimi/main")
    callbacks = []
    calls = []
    monkeypatch.setattr(frame, "_call_after_if_alive", lambda callback, *args: callbacks.append((callback, args)))
    class Client:
        def start(self):
            pass
        def get_status(self, session):
            calls.append("status")
            if failed and calls.count("status") == 1:
                raise RuntimeError("offline")
            return {"context_tokens": 20, "max_context_tokens": 100}
        def get_snapshot(self, session):
            calls.append("snapshot")
            return {"session": {"usage": {"input_tokens": 10, "output_tokens": 5}}}
        def get_auth(self):
            calls.append("quota")
            return {}
    monkeypatch.setattr(frame, "_ensure_kimi_client", lambda: Client())
    _information_command(frame, context_only=True)
    _information_command(frame)
    deadline = time.monotonic() + 2
    while frame._information_subscriptions().requests and time.monotonic() < deadline:
        if callbacks:
            callback, args = callbacks.pop(0)
            callback(*args)
        else:
            time.sleep(.01)
    assert calls.count("status") == 2 and calls.count("snapshot") == 1 and calls.count("quota") == 1
    assert not frame._information_subscriptions().requests
    assert target["kimi_session_total_tokens"] == 15
    assert not target["kimi_context_error"]


def test_mobile_kimi_adopts_usage_and_quota_when_desktop_window_closes(frame, wx_app, monkeypatch):
    _, target, published, _, _ = _scoped_information_fixture(frame, monkeypatch, "kimi/main")
    frame._current_chat_state = target
    frame.active_chat_id = frame.current_chat_id = "phone-a"
    assert frame._show_chat_information()
    monkeypatch.setattr(main.ChatFrame, "_request_kimi_quota", _REAL_KIMI_QUOTA_REQUEST)
    identity = frame._chat_information_identity(target, "kimi/main")
    frame._kimi_information_requests["phone-a"] = {"generation": 9, "identity": identity,
        "context_only": False, "context_revision": 0, "remaining": {"snapshot"},
        "visible_only": True, "dialog": frame._chat_information_dialog,
        "cache_owner": frame._information_cache_owner(target, "kimi"), "started": time.monotonic()}
    frame._kimi_quota_request = (17, identity)
    _information_command(frame)
    _information_command(frame)
    frame._chat_information_dialog.Close()
    wx_app.Yield()
    frame._apply_kimi_chat_information_result("phone-a", 9, identity, "snapshot",
        {"session": {"usage": {"input_tokens": 8, "output_tokens": 2}}}, False)
    frame._apply_kimi_quota(17, identity, {"kind": "not_applicable"}, False)
    assert target["kimi_session_total_tokens"] == 10
    assert "此登录方式不适用" in published[-1]["detail_rows"][4]
    assert published[-1]["rows"][2] == published[-1]["detail_rows"][4]
    assert not frame._information_subscriptions().requests
    assert not frame._scoped_kimi_quota_requests and frame._chat_information_dialog is None


@pytest.mark.parametrize("adopted", [False, True])
def test_kimi_completion_usage_outlives_closed_information_observers(frame, wx_app, monkeypatch, adopted):
    owner = "phone-a"
    chat = {"id": owner, "title": "owner", "model": "kimi/main", "kimi_session_id": "session-a",
            "turns": [{"question": "q", "answer_md": "a", "request_status": "done"}]}
    frame.active_chat_id = frame.current_chat_id = owner
    frame._current_chat_state = chat
    frame.active_session_turns = chat["turns"]
    frame.selected_model = "kimi/main"
    frame._save_state()
    callbacks, publishes, quota = [], [], []

    class Client:
        protocol_version = 1

        def start(self):
            pass

        def get_status(self, _session):
            return {"context_tokens": 2, "max_context_tokens": 10}

        def get_snapshot(self, _session):
            return {"session": {"usage": {"input_tokens": 21000, "output_tokens": 345}}}

    class ImmediateThread:
        def __init__(self, *, target, **_kwargs):
            self.target = target

        def start(self):
            self.target()

    monkeypatch.setattr(frame, "_kimi_client", Client())
    monkeypatch.setattr(main.ChatFrame, "_request_kimi_chat_information", _REAL_KIMI_INFORMATION_REQUEST)
    monkeypatch.setattr(frame, "_publish_remote_nats_event", publishes.append)
    monkeypatch.setattr(frame, "_request_kimi_quota", lambda *_args, **_kwargs: quota.append(True))
    with monkeypatch.context() as opening:
        opening.setattr(frame, "_request_kimi_chat_information", lambda *_args, **_kwargs: None)
        assert frame._show_chat_information()
    quota.clear()
    with monkeypatch.context() as worker:
        worker.setattr(main.threading, "Thread", ImmediateThread)
        worker.setattr(frame, "_call_after_if_alive", lambda fn, *args: callbacks.append((fn, args)))
        frame._request_kimi_chat_information(chat, "kimi/main", visible_only=True, context_only=True)
        frame._refresh_context_usage_after_done(chat, chat["turns"], 0, "kimi/main")
        if adopted:
            assert _information_command(frame, context_only=True)[0] == 200
        frame._chat_information_dialog.Close()
        if adopted:
            assert _information_command(frame, release=True)[0] == 200
        while callbacks:
            fn, args = callbacks.pop(0)
            fn(*args)
    wx_app.Yield()
    assert frame._current_chat_state["kimi_session_total_tokens"] == 21345
    frame._flush_codex_background_updates()
    assert frame.chat_store.load_chat(owner)["kimi_session_total_tokens"] == 21345
    assert any(event["type"] == "chat_session_usage" and event["session_usage"]["tokens"] == 21345 for event in publishes)
    assert not quota


@pytest.mark.parametrize("provider", ["codex", "kimi"])
def test_mobile_task_completion_refreshes_full_without_desktop_dialog(frame, wx_app, monkeypatch, provider):
    model = provider + "/main"
    desktop, target, _, codex_reads, ready = _scoped_information_fixture(frame, monkeypatch, model)
    turn = {"question": "q", "model": model, "request_status": "pending",
            provider + "_turn_id": "turn-mobile", "codex_thread_id": "thread-a", "kimi_session_id": "session-a"}
    target["turns"] = [turn]
    target[provider + "_turn_id"] = "turn-mobile"
    subscriptions = frame._information_subscriptions()
    # Install the phone's attention through the real command, before a terminal
    # event. Suppress only its separate opening read to isolate the trigger.
    with monkeypatch.context() as opening:
        opening.setattr(subscriptions, "request", lambda *_a, **_k: True)
        assert _information_command(frame)[0] == 200
    for method in ("_build_execution_entry", "_mark_chat_turns_dirty", "_refresh_visible_history_chat",
                   "_defer_codex_state_save", "_refresh_context_usage_after_done", "_play_finish_sound",
                   "_queue_remote_final", "_complete_clear_operation_turn"):
        monkeypatch.setattr(frame, method, lambda *_a, **_k: None)
    calls = []
    if provider == "codex":
        monkeypatch.setattr(main.ChatFrame, "_request_codex_chat_information", _REAL_CODEX_INFORMATION_REQUEST)
        frame._on_codex_event_for_chat("phone-a", main.CodexEvent(type="turn_completed",
            thread_id="thread-a", turn_id="turn-mobile", status="completed"))
        assert ready.wait(2) and len(codex_reads) == 1
        assert codex_reads[0]["chat_id"] == "phone-a" and codex_reads[0]["context_only"] is False
    else:
        monkeypatch.setattr(main.ChatFrame, "_request_kimi_chat_information", _REAL_KIMI_INFORMATION_REQUEST)
        monkeypatch.setattr(main.ChatFrame, "_request_kimi_quota", _REAL_KIMI_QUOTA_REQUEST)
        monkeypatch.setattr(frame, "_finalize_kimi_turn_state", lambda *_a: [0])
        class Client:
            def start(self):
                pass
            def get_status(self, native):
                calls.append(("status", native))
                return {"context_tokens": 10, "max_context_tokens": 100}
            def get_snapshot(self, native):
                calls.append(("snapshot", native))
                return {"session": {"usage": {"input_tokens": 3, "output_tokens": 4}}}
            def get_auth(self):
                calls.append(("quota", "phone-a"))
                return {}
        monkeypatch.setattr(frame, "_ensure_kimi_client", lambda: Client())
        frame._on_kimi_event_for_chat("phone-a", main.CodexEvent(type="turn_completed",
            thread_id="session-a", turn_id="turn-mobile", status="completed"))
        deadline = time.monotonic() + 2
        while len(calls) < 3 and time.monotonic() < deadline:
            wx_app.Yield()
            time.sleep(.01)
        assert calls.count(("status", "session-a")) == 1
        assert calls.count(("snapshot", "session-a")) == 1
        assert calls.count(("quota", "phone-a")) == 1
    assert frame._current_chat_state is desktop and frame._chat_information_dialog is None


@pytest.mark.parametrize(("provider", "stale_owner"), [("codex", False), ("kimi", False), ("kimi", True)])
def test_mobile_expired_desktop_information_request_starts_fresh(frame, monkeypatch, provider, stale_owner):
    _, target, _, reads, ready = _scoped_information_fixture(frame, monkeypatch, provider + "/main")
    identity = frame._chat_information_identity(target, provider + "/main")
    if provider == "codex":
        frame._chat_information_request = (None, 88, identity)
        frame._codex_information_started = time.monotonic() - 31
        frame._codex_information_context_generation = 0
        _information_command(frame)
        assert ready.wait(2) and reads[0]["generation"] != 88
        assert frame._chat_information_request is None
    else:
        monkeypatch.setattr(main.ChatFrame, "_request_kimi_chat_information", _REAL_KIMI_INFORMATION_REQUEST)
        frame._kimi_information_requests["phone-a"] = {"generation": 88, "identity": identity,
            "context_only": True, "started": time.monotonic() - (0 if stale_owner else 31),
            "cache_owner": ("old-owner",) if stale_owner else frame._information_cache_owner(target, "kimi")}
        calls = []
        class Client:
            def start(self):
                pass
            def get_status(self, native):
                calls.append("status")
                return {}
            def get_snapshot(self, native):
                calls.append("snapshot")
                ready.set()
                return {}
        monkeypatch.setattr(frame, "_ensure_kimi_client", lambda: Client())
        _information_command(frame)
        assert ready.wait(2) and calls == ["status", "snapshot"]
        assert frame._kimi_information_requests["phone-a"]["generation"] != 88


def test_mobile_snapshot_captures_generation_after_cache_validation(frame, monkeypatch):
    _, target, _, _, _ = _scoped_information_fixture(frame, monkeypatch)
    frame._set_chat_context_usage(target, {"source": "codex", "used_tokens": 20, "context_window": 100})
    target["codex_thread_id"] = "new-native"
    with monkeypatch.context() as opening:
        opening.setattr(frame._information_subscriptions(), "request", lambda *_a, **_k: True)
        status, snapshot = _information_command(frame)
    assert status == 200 and snapshot["owner_generation"] == target["codex_context_generation"] == 1
    assert snapshot["identity"][2] == "new-native" and "暂不可用" in snapshot["rows"][0]


@pytest.mark.parametrize("changed_field", ["codex_thread_id", "codex_account_id"])
def test_mobile_poll_keeps_identity_baseline_and_change_requests_full(frame, monkeypatch, changed_field):
    _, target, _, _, _ = _scoped_information_fixture(frame, monkeypatch)
    subscriptions = frame._information_subscriptions()
    calls = []
    monkeypatch.setattr(subscriptions, "request", lambda *args, **kw: calls.append(kw.get("context_only", False)))
    _information_command(frame)
    baseline = subscriptions.subscriptions["phone-page"]["sent"]
    _information_command(frame, context_only=True)
    assert subscriptions.subscriptions["phone-page"]["sent"] == baseline
    calls.clear()
    target[changed_field] = "new-owner"
    subscriptions.changed(target)
    assert calls == [False]
    _information_command(frame, generation=2, context_only=True)
    marker = subscriptions.subscriptions["phone-page"]["sent"]
    assert marker[0][2] == target["codex_thread_id"] and marker != baseline


def test_mobile_kimi_quota_first_binding_retires_old_usage_and_completes_current_owner(frame, monkeypatch):
    monkeypatch.setattr(main.ChatFrame, "_request_kimi_chat_information", _REAL_KIMI_INFORMATION_REQUEST)
    monkeypatch.setattr(main.ChatFrame, "_request_kimi_quota", _REAL_KIMI_QUOTA_REQUEST)
    _, target, _, _, _ = _scoped_information_fixture(frame, monkeypatch, "kimi/main")
    callbacks = []
    counters = {"status": 0, "snapshot": 0}
    monkeypatch.setattr(frame, "_call_after_if_alive", lambda fn, *args: callbacks.append((fn, args)))
    class Client:
        def start(self):
            pass
        def get_status(self, native):
            counters["status"] += 1
            return {"context_tokens": 99 if counters["status"] == 1 else 10, "max_context_tokens": 100}
        def get_snapshot(self, native):
            counters["snapshot"] += 1
            return {"session": {"usage": {"input_tokens": 666 if counters["snapshot"] == 1 else 7, "output_tokens": 0}}}
        def get_auth(self):
            return {"managed_provider": {"status": "authenticated"}}
        def get_oauth_userinfo(self):
            return {"kind": "ok", "userInfo": {"userId": "verified-account"}}
        def get_oauth_usage(self):
            return {"kind": "ok", "quota": {}}
    monkeypatch.setattr(frame, "_ensure_kimi_client", lambda: Client())
    _information_command(frame)
    deadline = time.monotonic() + 2
    while len(callbacks) < 3 and time.monotonic() < deadline:
        time.sleep(.01)
    assert len(callbacks) == 3
    old_usage = [(fn, args) for fn, args in callbacks if fn.__name__ == "_apply_kimi_chat_information_result"]
    quota = next((fn, args) for fn, args in callbacks if fn.__name__ == "_apply_kimi_quota")
    callbacks.clear()
    # Force the usage callback to handle rejection itself; normal owner-change
    # notification may already start the replacement before it arrives.
    with monkeypatch.context() as binding:
        binding.setattr(frame._information_subscriptions(), "changed", lambda *_a: None)
        quota[0](*quota[1])
    assert target["kimi_verified_account_id"] == "verified-account"
    for fn, args in old_usage:
        fn(*args)
    assert target.get("kimi_session_total_tokens") != 666
    assert (target.get("context_usage") or {}).get("used_tokens") != 99
    deadline = time.monotonic() + 2
    while frame._information_subscriptions().requests and time.monotonic() < deadline:
        if callbacks:
            fn, args = callbacks.pop(0)
            fn(*args)
        else:
            time.sleep(.01)
    assert not frame._information_subscriptions().requests
    assert target["kimi_session_total_tokens"] == 7 and counters == {"status": 2, "snapshot": 2}


@pytest.mark.parametrize("model", ["codex/main", "kimi/main"])
@pytest.mark.parametrize("control", ["input_edit", "answer_list", "history_list", "notes_editor"])
def test_epic1_alt_y_restores_every_focus(frame, wx_app, model, control):
    frame.Show()
    frame.view_mode = "active"
    frame.selected_model = model
    frame.active_chat_id = "epic1"
    frame._current_chat_state = {"id": "epic1", "model": model, "codex_thread_id": "native", "kimi_session_id": "native"}
    frame._apply_detail_panel_mode("answers")
    if control == "notes_editor":
        frame.notes_controller.notes_view = "note_edit"
        frame._notes_sync_view_visibility()
    frame.Raise()
    ctypes.WinDLL("user32", use_last_error=True).SetForegroundWindow(int(frame.GetHandle()))
    wx_app.Yield()
    target = getattr(frame, control)
    target.SetFocus()
    wx_app.Yield()
    assert target.IsShownOnScreen() and target.IsEnabled()
    assert main.wx.Window.FindFocus() is target
    event = main.wx.KeyEvent(main.wx.wxEVT_CHAR_HOOK)
    event.SetKeyCode(ord("Y"))
    event.SetAltDown(True)
    frame._on_char_hook(event)
    dialog = frame._chat_information_dialog
    assert dialog is not None
    assert dialog.focus_target is target
    wx_app.Yield()
    assert main.wx.Window.FindFocus() is dialog.information_list
    assert dialog.context_timer.GetInterval() == 10000
    dialog._on_char_hook(SimpleNamespace(GetKeyCode=lambda: main.wx.WXK_ESCAPE))
    wx_app.Yield()
    assert frame._chat_information_dialog is None
    assert main.wx.Window.FindFocus() is target


@pytest.mark.parametrize("model", ["codex/main", "kimi/main"])
def test_epic1_context_timer_and_closed_lifetime(frame, wx_app, monkeypatch, model):
    frame.Show()
    frame.view_mode = "active"
    frame.selected_model = model
    frame.active_chat_id = "epic1"
    frame._current_chat_state = {"id": "epic1", "model": model, "codex_thread_id": "native", "kimi_session_id": "native"}
    calls = []
    method = "_request_codex_chat_information" if model.startswith("codex") else "_request_kimi_chat_information"
    monkeypatch.setattr(frame, method, lambda *_a, **kw: calls.append(kw.get("context_only", False)))
    assert frame._show_chat_information()
    assert calls == [False]
    dialog = frame._chat_information_dialog
    dialog._on_context_timer(None)
    assert calls == [False, True]
    frame._chat_information_request = (None, 3, dialog.identity)
    frame._kimi_information_requests["epic1"] = {"visible_only": True}
    dialog.Close()
    wx_app.Yield()
    assert frame._chat_information_request is None
    assert "epic1" not in frame._kimi_information_requests
    dialog._on_context_timer(None)
    assert calls == [False, True]


def test_epic1_codex_pull_rejects_event_revision_and_keeps_failure_cache(frame, wx_app):
    frame.Show()
    frame.view_mode = "active"
    frame.selected_model = "codex/main"
    frame.active_chat_id = "epic1"
    chat = {"id": "epic1", "model": "codex/main", "codex_thread_id": "native"}
    frame._current_chat_state = chat
    assert frame._show_chat_information()
    identity = frame._chat_information_dialog.identity
    def apply(generation, usage=None, error=None):
        frame._chat_information_request = (None, generation, identity)
        frame._apply_codex_chat_information("epic1", {}, {"identity": list(identity), "generation": generation,
            "context_only": True, "native_usage": usage or {}, "usage_error": error})
    native = {"context_usage": {"source": "codex", "used_tokens": 120, "context_window": 1000},
              "session_total_tokens": 900, "observed_at": "2026-09-30T01:00:00Z"}
    apply(1, native)
    assert chat["codex_session_total_tokens"] == 900
    assert "12.0%" in frame._chat_information_dialog.information_list.GetString(0)
    apply(2, error="offline")
    assert "查询失败" in frame._chat_information_dialog.information_list.GetString(0)
    assert chat["codex_session_total_tokens"] == 900
    chat["codex_usage_revision"] = 1
    apply(3, {"session_total_tokens": 9999})
    assert chat["codex_session_total_tokens"] == 900
    frame._codex_information_revision = 1
    apply(4, native)
    assert "查询失败" not in frame._chat_information_dialog.information_list.GetString(0)
    frame._chat_information_dialog.Close()
    wx_app.Yield()


@pytest.mark.parametrize("provider", ["codex", "kimi"])
@pytest.mark.parametrize("field", ["session", "account"])
def test_epic1_cached_usage_is_invalidated_without_callback(frame, provider, field):
    model = provider + "/main"
    native_key = "codex_thread_id" if provider == "codex" else "kimi_session_id"
    chat = {"id": "epic1", "model": model, native_key: "old", provider + "_account_id": "a",
            provider + "_session_total_tokens": 900}
    frame._set_chat_context_usage(chat, {"source": provider, "used_tokens": 120, "context_window": 1000})
    chat[native_key if field == "session" else provider + "_account_id"] = "new"
    rows = frame._chat_information_rows(chat, model)
    assert "暂不可用" in rows[0] and "暂不可用" in rows[1]
    assert chat[provider + "_session_total_tokens"] is None


def test_epic1_old_kimi_callback_does_not_clear_new_session_cache(frame):
    chat = {"id": "epic1", "model": "kimi/main", "kimi_session_id": "new", "kimi_session_total_tokens": 900}
    frame._current_chat_state = chat
    frame.active_chat_id = frame.current_chat_id = "epic1"
    frame._set_chat_context_usage(chat, {"source": "kimi", "used_tokens": 120, "context_window": 1000})
    identity = ("epic1", "kimi/main", "old", "")
    frame._kimi_information_requests["epic1"] = {"generation": 1, "identity": identity}
    frame._apply_kimi_chat_information_result("epic1", 1, identity, "snapshot", None, True)
    assert chat["kimi_session_total_tokens"] == 900


def test_epic1_real_kimi_context_only_updates_status_without_snapshot(frame, wx_app, monkeypatch):
    frame.Show()
    frame.view_mode = "active"
    frame.selected_model = "kimi/main"
    frame.active_chat_id = frame.current_chat_id = "epic1"
    chat = {"id": "epic1", "model": "kimi/main", "kimi_session_id": "native"}
    frame._current_chat_state = chat
    assert frame._show_chat_information()
    calls = []
    class Client:
        def start(self):
            pass
        def get_status(self, session):
            calls.append("status")
            return {"context_tokens": 120, "max_context_tokens": 1000}
        def get_snapshot(self, session):
            calls.append("snapshot")
            return {}
    monkeypatch.setattr(frame, "_ensure_kimi_client", lambda: Client())
    monkeypatch.setattr(main.ChatFrame, "_request_kimi_chat_information", _REAL_KIMI_INFORMATION_REQUEST)
    frame._chat_information_dialog._on_context_timer(None)
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline and "12.0%" not in frame._chat_information_dialog.information_list.GetString(0):
        wx_app.Yield()
        time.sleep(.01)
    assert calls == ["status"]
    assert "12.0%" in frame._chat_information_dialog.information_list.GetString(0)
    frame._chat_information_dialog.Close()
    wx_app.Yield()


@pytest.mark.parametrize("first_binding", [False, True])
def test_epic1_quota_error_or_first_identity_does_not_delete_usage(frame, wx_app, first_binding):
    frame.Show()
    frame.view_mode = "active"
    frame.selected_model = "kimi/main"
    frame.active_chat_id = frame.current_chat_id = "epic1"
    chat = {"id": "epic1", "model": "kimi/main", "kimi_session_id": "native",
            "kimi_session_total_tokens": 900, "kimi_total_observed_at": 1700000000,
            "kimi_verified_account_id": "" if first_binding else "A"}
    frame._current_chat_state = chat
    frame._set_chat_context_usage(chat, {"source": "kimi", "used_tokens": 120,
                                       "context_window": 1000, "updated_at": 1700000000})
    assert frame._show_chat_information()
    dialog = frame._chat_information_dialog
    before = list(dialog.information_list.GetStrings())[:2]
    frame._kimi_quota_request = (1, dialog.identity)
    payload = {"kind": "ok", "_account_id": "A", "quota": {}} if first_binding else None
    frame._apply_kimi_quota(1, dialog.identity, payload, not first_binding)
    assert chat["kimi_verified_account_id"] == "A"
    assert list(dialog.information_list.GetStrings())[:2] == before
    if not first_binding:
        assert "查询失败" in dialog.information_list.GetString(4)
    dialog.Close()
    wx_app.Yield()


def test_epic1_total_only_native_timestamp_and_send_failure(frame, wx_app):
    frame.Show()
    frame.view_mode = "active"
    frame.selected_model = "codex/main"
    frame.active_chat_id = "epic1"
    chat = {"id": "epic1", "model": "codex/main", "codex_thread_id": "native"}
    frame._current_chat_state = chat
    assert frame._show_chat_information()
    dialog = frame._chat_information_dialog
    frame._chat_information_request = (None, 1, dialog.identity)
    frame._apply_codex_chat_information("epic1", {}, {"identity": list(dialog.identity), "generation": 1,
        "context_only": True, "native_usage": {"context_usage": None, "session_total_tokens": 900,
                                                  "observed_at": "2026-09-30T01:00:00Z"}})
    assert chat["codex_total_observed_at"] == main.datetime.fromisoformat("2026-09-30T01:00:00+00:00").timestamp()
    previous_stamp = chat["codex_total_observed_at"]
    frame._chat_information_request = (None, 2, dialog.identity)
    frame._fail_codex_chat_information_request(2, dialog.identity)
    assert "查询失败" in dialog.information_list.GetString(1)
    assert chat["codex_session_total_tokens"] == 900 and chat["codex_total_observed_at"] == previous_stamp
    dialog.Close()
    wx_app.Yield()


@pytest.fixture(autouse=True)
def _disable_external_codex_information_reads(monkeypatch):
    monkeypatch.setattr(main.ChatFrame, "_request_codex_chat_information", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(main.ChatFrame, "_request_kimi_chat_information", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(main.ChatFrame, "_request_kimi_quota", lambda *_args, **_kwargs: None)


def _send_key(window, key):
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    hwnd = int(window.GetHandle())
    user32.SendMessageW(hwnd, 0x0100, key, 1)
    user32.SendMessageW(hwnd, 0x0101, key, 1 | (1 << 30) | (1 << 31))


def test_kimi_quota_rows_keep_focus_and_reject_stale_owner(frame, wx_app, monkeypatch):
    class LocalClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 7, 31, 13).astimezone(tz) if tz else datetime(2026, 7, 31, 13)

    monkeypatch.setattr(chat_information, "datetime", LocalClock)
    frame.Show()
    frame.view_mode = "active"
    frame.selected_model = "kimi/main"
    frame.active_chat_id = "chat-q"
    chat = {"id": "chat-q", "model": "kimi/main", "kimi_session_id": "session-q",
            "kimi_account_id": "account-q"}
    frame._current_chat_state = chat
    frame.input_edit.SetFocus()
    wx_app.Yield()
    assert frame._show_chat_information()
    dialog = frame._chat_information_dialog
    dialog.information_list.SetSelection(4)
    dialog.information_list.SetFocus()
    identity = dialog.identity
    frame._kimi_quota_request = (1, identity)
    frame._apply_kimi_quota(1, identity, {
        "kind": "ok", "quota": {"usages": {
            "limit5h": {"usedRatio": .25, "resetAt": datetime(2026, 7, 31, 14, 5).astimezone(timezone.utc).isoformat()},
            "limit7d": {"usedRatio": .5, "resetAt": datetime(2026, 8, 3, 9, 30).astimezone(timezone.utc).isoformat()}}}}, False)
    rows = list(dialog.information_list.GetStrings())
    assert rows[4].startswith("Kimi 五小时额度：已用 25.0%，本地重置 周五 14点05分（上次更新于 ")
    assert rows[5].startswith("Kimi 七日额度：已用 50.0%，本地重置 下周一 09点30分（上次更新于 ")
    assert dialog.information_list.GetSelection() == 4
    assert main.wx.Window.FindFocus() is dialog.information_list
    chat["kimi_session_id"] = "session-new"
    frame._apply_kimi_quota(1, identity, None, True)
    assert chat["kimi_quota_payload"]["kind"] == "ok"
    dialog.Close()
    wx_app.Yield()
    assert frame._show_chat_information()
    dialog = frame._chat_information_dialog
    assert "上次更新于" in dialog.information_list.GetStrings()[4]
    dialog.Close()
    wx_app.Yield()


def test_kimi_quota_without_session_and_timer_skips_session_reads(frame, wx_app, monkeypatch):
    frame.Show()
    frame.view_mode = "active"
    frame.selected_model = "kimi/main"
    frame.active_chat_id = "chat-q"
    chat = {"id": "chat-q", "model": "kimi/main"}
    frame._current_chat_state = chat
    calls = []
    monkeypatch.setattr(frame, "_request_kimi_chat_information", lambda *_a, **_k: calls.append("session"))
    monkeypatch.setattr(frame, "_request_kimi_quota", lambda *_a, **_k: calls.append("quota"))
    assert frame._show_chat_information()
    assert calls == ["session", "quota"]
    calls.clear()
    dialog = frame._chat_information_dialog
    dialog._on_refresh_timer(None)
    assert calls == ["quota"]
    dialog.Close()
    wx_app.Yield()


def test_kimi_quota_explicit_auth_states():
    assert "不适用" in main.ChatFrame._kimi_quota_labels({"kind": "not_applicable"})[0]
    assert "未登录" in main.ChatFrame._kimi_quota_labels({"kind": "unauthenticated"})[0]
    assert "未登录" in main.ChatFrame._kimi_quota_labels({"kind": "error", "error": {"code": "unauthorized"}})[0]
    assert "查询失败" in main.ChatFrame._kimi_quota_labels({"kind": "error", "error": {"code": "not_applicable"}})[0]
    assert "查询失败" in main.ChatFrame._kimi_quota_labels({"kind": "error"})[0]


def test_kimi_event_and_rest_context_share_usage_parser(frame):
    values = {"context_tokens": 300, "max_context_tokens": 1200}
    event = main.CodexEvent(type="thread_status_changed", usage=values)
    direct = frame._kimi_context_usage_from_values(values)
    via_event = frame._kimi_context_usage_payload(event)
    assert {key: value for key, value in direct.items() if key != "updated_at"} == {
        key: value for key, value in via_event.items() if key != "updated_at"}


def test_kimi_quota_account_result_replaces_previous_account(frame, wx_app):
    frame.Show()
    frame.view_mode = "active"
    frame.selected_model = "kimi/main"
    frame.active_chat_id = "chat-q"
    chat = {"id": "chat-q", "model": "kimi/main"}
    frame._current_chat_state = chat
    assert frame._show_chat_information()
    identity = frame._chat_information_dialog.identity
    for generation, user_id, ratio in ((1, "user-1", .2), (2, "user-2", .7)):
        frame._kimi_quota_request = (generation, identity)
        frame._apply_kimi_quota(generation, identity, {"kind": "ok", "_account_id": user_id,
            "quota": {"usages": {"limit5h": {"usedRatio": ratio}}}}, False)
    assert chat["kimi_quota_owner"] == "user-2"
    assert chat["kimi_verified_account_id"] == "user-2"
    assert "70.0%" in frame._chat_information_dialog.information_list.GetString(4)
    assert "上次更新于" in frame._chat_information_dialog.information_list.GetString(4)
    chat["kimi_verified_account_id"] = "user-3"
    frame._refresh_chat_information(chat)
    assert "暂不可用" in frame._chat_information_dialog.information_list.GetString(4)
    frame._kimi_quota_request = (3, identity)
    frame._apply_kimi_quota(2, identity, {"kind": "ok", "_account_id": "user-2",
        "quota": {"usages": {"limit5h": {"usedRatio": .9}}}}, False)
    assert chat["kimi_verified_account_id"] == "user-3"
    assert "暂不可用" in frame._chat_information_dialog.information_list.GetString(4)
    same_payload = chat["kimi_quota_payload"]
    frame._kimi_quota_request = (4, identity)
    frame._apply_kimi_quota(4, identity, same_payload, False)
    assert chat["kimi_verified_account_id"] == "user-2"
    assert "70.0%" in frame._chat_information_dialog.information_list.GetString(4)
    frame._chat_information_dialog.Close()
    wx_app.Yield()


def test_kimi_quota_http_401_is_unlogged_and_reopen_clears_cache(frame, wx_app, monkeypatch):
    frame.Show()
    frame.view_mode = "active"
    frame.selected_model = "kimi/main"
    frame.active_chat_id = "chat-q"
    chat = {"id": "chat-q", "model": "kimi/main"}
    frame._current_chat_state = chat
    assert frame._show_chat_information()
    monkeypatch.setattr(main.ChatFrame, "_request_kimi_quota", _REAL_KIMI_QUOTA_REQUEST)

    class ImmediateThread:
        def __init__(self, target=None, **_kwargs):
            self.target = target

        def start(self):
            self.target()

    class Client:
        def start(self):
            pass

        def get_auth(self):
            return {"managed_provider": {"status": "authenticated"}}

        def get_oauth_userinfo(self):
            return {"kind": "ok", "userInfo": {"userId": "user-1"}}

        def get_oauth_usage(self):
            raise main.KimiServerError("unauthorized", status_code=401)

    monkeypatch.setattr(main.threading, "Thread", ImmediateThread)
    monkeypatch.setattr(frame, "_ensure_kimi_client", lambda: Client())
    frame._request_kimi_quota(chat, "kimi/main")
    wx_app.Yield()
    assert "未登录" in frame._chat_information_dialog.information_list.GetString(4)
    frame._chat_information_dialog.Close()
    wx_app.Yield()
    monkeypatch.setattr(main.ChatFrame, "_request_kimi_quota", lambda *_a, **_k: None)
    assert frame._show_chat_information()
    assert "暂不可用" in frame._chat_information_dialog.information_list.GetString(4)
    frame._chat_information_dialog.Close()
    wx_app.Yield()


def test_kimi_quota_dialog_timer_account_switch_rejects_late_a_without_session(frame, wx_app, monkeypatch):
    jobs, callbacks, calls = [], [], []
    account = ["A"]
    frame.Show()
    wx_app.Yield()

    class QueuedThread:
        def __init__(self, target=None, **_kwargs):
            self.target = target

        def start(self):
            jobs.append(self.target)

    class Client:
        def start(self):
            calls.append("start")

        def get_auth(self):
            calls.append("auth")
            return {"managed_provider": {"status": "authenticated"}}

        def get_oauth_userinfo(self):
            calls.append("userinfo")
            return {"kind": "ok", "userInfo": {"userId": account[0]}}

        def get_oauth_usage(self):
            calls.append("usage")
            ratio = .2 if account[0] == "A" else .7
            return {"kind": "ok", "quota": {"usages": {"limit5h": {"usedRatio": ratio}}}}

    monkeypatch.setattr(main.ChatFrame, "_request_kimi_quota", _REAL_KIMI_QUOTA_REQUEST)
    monkeypatch.setattr(main.threading, "Thread", QueuedThread)
    monkeypatch.setattr(frame, "_ensure_kimi_client", lambda: Client())
    monkeypatch.setattr(frame, "_call_after_if_alive", lambda callback, *args: callbacks.append((callback, args)))
    frame.view_mode = "active"
    frame.selected_model = "kimi/main"
    frame.active_chat_id = "chat-q"
    frame._current_chat_state = {"id": "chat-q", "model": "kimi/main"}
    frame.input_edit.SetFocus()
    wx_app.Yield()
    assert frame._show_chat_information()
    dialog = frame._chat_information_dialog
    dialog.information_list.SetSelection(4)
    dialog.information_list.SetFocus()
    assert len(jobs) == 1
    jobs.pop(0)()
    assert len(callbacks) == 1
    account[0] = "B"
    dialog._on_refresh_timer(None)
    assert len(jobs) == 1
    jobs.pop(0)()
    # Apply B first, then the delayed A callback.
    callback_b, args_b = callbacks.pop(1)
    callback_b(*args_b)
    callback_a, args_a = callbacks.pop(0)
    callback_a(*args_a)
    wx_app.Yield()
    assert frame._current_chat_state["kimi_quota_owner"] == "B"
    assert "70.0%" in dialog.information_list.GetString(4)
    assert dialog.information_list.GetSelection() == 4
    assert main.wx.Window.FindFocus() is dialog.information_list
    assert "status" not in calls and "snapshot" not in calls
    assert calls.count("usage") == 2
    dialog.Close()
    wx_app.Yield()


def test_kimi_quota_real_thread_delivers_to_wx_dialog(frame, wx_app, monkeypatch):
    account = ["A"]
    calls = []

    class Client:
        def start(self):
            pass

        def get_auth(self):
            return {"managed_provider": {"status": "authenticated"}}

        def get_oauth_userinfo(self):
            return {"kind": "ok", "userInfo": {"userId": account[0]}}

        def get_oauth_usage(self):
            calls.append("usage")
            return {"kind": "ok", "quota": {"usages": {"limit5h": {
                "usedRatio": .2 if account[0] == "A" else .7}}}}

    monkeypatch.setattr(main.ChatFrame, "_request_kimi_quota", _REAL_KIMI_QUOTA_REQUEST)
    monkeypatch.setattr(frame, "_ensure_kimi_client", lambda: Client())
    frame.Show()
    frame.view_mode = "active"
    frame.selected_model = "kimi/main"
    frame.active_chat_id = "chat-q"
    chat = {"id": "chat-q", "model": "kimi/main"}
    frame._current_chat_state = chat
    frame.input_edit.SetFocus()
    wx_app.Yield()
    assert frame._show_chat_information()
    dialog = frame._chat_information_dialog
    dialog.information_list.SetSelection(4)
    dialog.information_list.SetFocus()

    def pump_until_owner(expected):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            wx_app.Yield()
            if chat.get("kimi_quota_owner") == expected:
                return
        pytest.fail(f"quota callback for {expected} was not delivered")

    pump_until_owner("A")
    assert "20.0%" in dialog.information_list.GetString(4)
    account[0] = "B"
    dialog._on_refresh_timer(None)
    pump_until_owner("B")
    assert "70.0%" in dialog.information_list.GetString(4)
    assert calls == ["usage", "usage"]
    assert dialog.information_list.GetSelection() == 4
    assert main.wx.Window.FindFocus() is dialog.information_list
    dialog.Close()
    wx_app.Yield()


def test_kimi_quota_timer_rolls_into_local_week_and_preserves_selection(frame, wx_app, monkeypatch):
    clock = [datetime(2028, 12, 31, 23, 59)]

    class ClockDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock[0].astimezone(tz) if tz else clock[0]

    monkeypatch.setattr(chat_information, "datetime", ClockDateTime)
    frame.Show()
    frame.view_mode = "active"
    frame.selected_model = "kimi/main"
    frame.active_chat_id = "chat-q"
    chat = {"id": "chat-q", "model": "kimi/main"}
    frame._current_chat_state = chat
    assert frame._show_chat_information()
    dialog = frame._chat_information_dialog
    dialog.information_list.SetSelection(5)
    dialog.information_list.SetFocus()
    identity = dialog.identity
    frame._kimi_quota_request = (1, identity)
    frame._apply_kimi_quota(1, identity, {"kind": "ok", "_account_id": "A", "quota": {"usages": {
        "limit5h": {"usedRatio": .25, "resetAt": "2029-01-01T00:30:00"},
        "limit7d": {"usedRatio": .5, "resetAt": datetime(2029, 1, 1, 9, 30).astimezone(timezone.utc).isoformat()}}}}, False)
    first = dialog.information_list.GetString(5)
    assert "下周一 09点30分" in first
    assert "已用 25.0%，重置时间暂不可用" in dialog.information_list.GetString(4)
    calls = []
    monkeypatch.setattr(frame, "_request_kimi_quota", lambda *_a: calls.append("quota"))
    clock[0] = datetime(2029, 1, 1, 0, 0)
    dialog._on_refresh_timer(None)
    second = dialog.information_list.GetString(5)
    assert second.startswith("Kimi 七日额度：已用 50.0%，本地重置 周一 09点30分")
    assert calls == ["quota"]
    clock[0] = datetime(2029, 1, 1, 10, 0)
    dialog._on_refresh_timer(None)
    assert dialog.information_list.GetString(5).startswith("Kimi 七日额度：已过期")
    assert dialog.information_list.GetSelection() == 5
    assert main.wx.Window.FindFocus() is dialog.information_list
    dialog.Close()
    wx_app.Yield()


def test_kimi_identical_quota_reply_updates_query_time_without_same_minute_repaint(frame, wx_app, monkeypatch):
    frame.Show()
    frame.view_mode = "active"
    frame.selected_model = "kimi/main"
    frame.active_chat_id = "chat-q"
    chat = {"id": "chat-q", "model": "kimi/main"}
    frame._current_chat_state = chat
    assert frame._show_chat_information()
    dialog = frame._chat_information_dialog
    identity = dialog.identity
    payload = {"kind": "ok", "_account_id": "A", "quota": {"usages": {
        "limit5h": {"usedRatio": .2}}}}
    now = [1_700_000_000.0]
    with monkeypatch.context() as patch:
        patch.setattr(main.time, "time", lambda: now[0])
        frame._kimi_quota_request = (1, identity)
        frame._apply_kimi_quota(1, identity, payload, False)
        first_rows = list(dialog.information_list.GetStrings())
        assert "已用 20.0%，重置时间暂不可用" in first_rows[4]
        now[0] += 20
        frame._kimi_quota_request = (2, identity)
        frame._apply_kimi_quota(2, identity, payload, False)
        assert chat["kimi_quota_updated_at"] == now[0]
        assert list(dialog.information_list.GetStrings()) == first_rows
        now[0] += 60
        frame._kimi_quota_request = (3, identity)
        frame._apply_kimi_quota(3, identity, payload, False)
        assert "上次更新于" in dialog.information_list.GetString(4)
        assert list(dialog.information_list.GetStrings()) != first_rows
        now[0] += 60
        frame._kimi_quota_request = (4, identity)
        frame._apply_kimi_quota(4, identity, {"kind": "error"}, False)
        assert "kimi_quota_updated_at" not in chat
    dialog.Close()
    wx_app.Yield()


def test_kimi_turn_completion_requests_visible_quota(frame, wx_app, monkeypatch):
    frame.Show()
    frame.view_mode = "active"
    frame.selected_model = "kimi/main"
    frame.active_chat_id = frame.current_chat_id = "chat-q"
    turn = {"question": "q", "model": "kimi/main", "request_status": "pending",
            "kimi_turn_id": "turn-q"}
    chat = {"id": "chat-q", "model": "kimi/main", "kimi_session_id": "session-q",
            "turns": [turn], "kimi_turn_active": True}
    frame._current_chat_state = chat
    frame.active_session_turns = chat["turns"]
    assert frame._show_chat_information()
    calls = []
    monkeypatch.setattr(frame, "_finalize_kimi_turn_state", lambda *_a: [0])
    monkeypatch.setattr(frame, "_request_kimi_quota", lambda *_a: calls.append("quota"))
    monkeypatch.setattr(frame, "_request_execution_list_sync", lambda *_a: None)
    monkeypatch.setattr(frame, "_defer_chat_state_save", lambda: None)
    monkeypatch.setattr(frame, "_refresh_context_usage_after_done", lambda *_a: None)
    monkeypatch.setattr(frame, "_update_active_answer_row", lambda *_a: None)
    monkeypatch.setattr(frame, "_mark_chat_turns_dirty", lambda *_a, **_k: None)
    monkeypatch.setattr(frame, "_append_completed_answer_to_answer_list", lambda *_a: False)
    monkeypatch.setattr(frame, "_refresh_answer_list_preserving_selection", lambda **_k: None)
    monkeypatch.setattr(frame, "_build_execution_entry", lambda *_a: None)
    frame._on_kimi_event_for_chat("chat-q", main.CodexEvent(
        type="turn_completed", thread_id="session-q", turn_id="turn-q", status="completed"))
    assert calls == ["quota"]
    frame._chat_information_dialog.Close()
    wx_app.Yield()


def test_kimi_archived_turn_completion_requests_visible_quota(frame, wx_app, monkeypatch):
    frame.Show()
    frame.view_mode = "history"
    frame.view_history_id = "chat-old"
    frame.active_chat_id = frame.current_chat_id = "chat-current"
    turn = {"question": "q", "model": "kimi/main", "request_status": "pending",
            "kimi_turn_id": "turn-old"}
    archived = {"id": "chat-old", "model": "kimi/main", "kimi_session_id": "session-old", "turns": [turn]}
    monkeypatch.setattr(frame, "_find_archived_chat", lambda chat_id: archived if chat_id == "chat-old" else None)
    monkeypatch.setattr(frame, "_kimi_event_is_compatible_with_chat", lambda *_a: True)
    monkeypatch.setattr(frame, "_kimi_event_turn_index", lambda *_a: 0)
    assert frame._show_chat_information()
    calls = []
    monkeypatch.setattr(frame, "_finalize_kimi_turn_state", lambda *_a: [0])
    monkeypatch.setattr(frame, "_request_kimi_quota", lambda *_a: calls.append("quota"))
    monkeypatch.setattr(frame, "_mark_chat_turns_dirty", lambda *_a, **_k: None)
    monkeypatch.setattr(frame, "_refresh_visible_history_chat", lambda *_a: None)
    monkeypatch.setattr(frame, "_defer_codex_state_save", lambda: None)
    monkeypatch.setattr(frame, "_build_execution_entry", lambda *_a: None)
    frame._on_kimi_event_for_chat("chat-old", main.CodexEvent(
        type="turn_completed", thread_id="session-old", turn_id="turn-old", status="completed"))
    assert calls == ["quota"]
    frame._chat_information_dialog.Close()
    wx_app.Yield()


@pytest.mark.parametrize(("provider", "expected"), [
    (None, "不适用"),
    ({"status": "unauthenticated"}, "未登录"),
    ({"status": "expired"}, "未登录"),
    ({"status": "revoked"}, "未登录"),
])
def test_kimi_quota_dialog_auth_states_without_session(frame, wx_app, monkeypatch, provider, expected):
    class ImmediateThread:
        def __init__(self, target=None, **_kwargs):
            self.target = target

        def start(self):
            self.target()

    class Client:
        def start(self):
            pass

        def get_auth(self):
            return {"managed_provider": provider}

        def get_oauth_userinfo(self):
            pytest.fail("userinfo must not be read for this auth state")

        def get_oauth_usage(self):
            pytest.fail("usage must not be read for this auth state")

    monkeypatch.setattr(main.ChatFrame, "_request_kimi_quota", _REAL_KIMI_QUOTA_REQUEST)
    monkeypatch.setattr(main.threading, "Thread", ImmediateThread)
    monkeypatch.setattr(frame, "_ensure_kimi_client", lambda: Client())
    frame.Show()
    frame.view_mode = "active"
    frame.selected_model = "kimi/main"
    frame.active_chat_id = "chat-q"
    frame._current_chat_state = {"id": "chat-q", "model": "kimi/main"}
    assert frame._show_chat_information()
    wx_app.Yield()
    assert expected in frame._chat_information_dialog.information_list.GetString(4)
    frame._chat_information_dialog.Close()
    wx_app.Yield()


def test_codex_chat_information_list_arrows_and_escape_restore_focus(frame, wx_app):
    frame.Show()
    frame.view_mode = "active"
    frame.selected_model = "codex/main"
    frame.active_chat_id = "chat-1"
    frame.active_codex_thread_id = "thread-1"
    frame._current_chat_state = {
        "id": "chat-1", "model": "codex/main", "codex_thread_id": "thread-1",
        "context_usage": {"used_tokens": 11891, "context_window": 258400,
                          "source": "codex", "exact": True, "fresh": True},
    }
    frame.input_edit.SetFocus()
    wx_app.Yield()

    assert frame._show_chat_information()
    dialog = frame._chat_information_dialog
    wx_app.Yield()
    assert main.wx.Window.FindFocus() is dialog.information_list
    assert dialog.information_list.GetStrings()[0] == "当前上下文：已用 4.6%（11891 / 258400 token）"
    assert dialog.information_list.GetCount() == 6

    _send_key(dialog.information_list, 0x28)
    wx_app.Yield()
    assert dialog.information_list.GetSelection() == 1
    _send_key(dialog.information_list, 0x26)
    wx_app.Yield()
    assert dialog.information_list.GetSelection() == 0

    _send_key(dialog.information_list, 0x1B)
    wx_app.Yield()
    assert frame._chat_information_dialog is None
    assert not frame.IsIconized()
    assert main.wx.Window.FindFocus() is frame.input_edit


def test_codex_information_timer_queries_without_unneeded_row_refresh(frame, wx_app, monkeypatch):
    frame.Show()
    frame.view_mode = "active"
    frame.selected_model = "codex/main"
    frame.active_chat_id = "chat-t"
    frame._current_chat_state = {"id": "chat-t", "model": "codex/main", "codex_thread_id": "thread-t"}
    assert frame._show_chat_information()
    calls = []
    monkeypatch.setattr(frame, "_refresh_chat_information", lambda *_a: calls.append("refresh"))
    monkeypatch.setattr(frame, "_request_codex_chat_information", lambda *_a: calls.append("request"))
    frame._chat_information_dialog._on_refresh_timer(None)
    assert calls == ["request"]
    frame._chat_information_dialog.Close()
    wx_app.Yield()


def test_chat_information_is_unavailable_for_other_models_and_unchanged_rows_keep_focus(frame, wx_app):
    frame.Show()
    frame.view_mode = "active"
    frame.selected_model = "openai/gpt-5.2"
    frame._current_chat_state = {"id": "chat-1", "model": "openai/gpt-5.2"}
    frame._on_chat_information_menu_open(SimpleNamespace(Skip=lambda: None))
    item = frame.GetMenuBar().FindItemById(int(frame._chat_information_menu_id))
    assert not item.IsEnabled()
    assert not frame._show_chat_information()

    frame.selected_model = "kimi/main"
    frame._current_chat_state = {"id": "chat-2", "model": "kimi/main", "kimi_session_id": "session-2"}
    frame._on_chat_information_menu_open(SimpleNamespace(Skip=lambda: None))
    assert item.IsEnabled()
    frame.input_edit.SetFocus()
    wx_app.Yield()
    assert frame._show_chat_information()
    dialog = frame._chat_information_dialog
    dialog.information_list.SetSelection(1)
    dialog.information_list.SetFocus()
    wx_app.Yield()
    frame._refresh_chat_information(frame._current_chat_state)
    assert dialog.information_list.GetSelection() == 1
    assert main.wx.Window.FindFocus() is dialog.information_list
    dialog.Close()
    wx_app.Yield()


@pytest.mark.parametrize("identity_change", ["chat", "thread", "account"])
def test_stale_chat_information_refresh_cannot_cross_identity(frame, wx_app, identity_change):
    frame.Show()
    frame.view_mode = "active"
    frame.selected_model = "codex/main"
    chat = {
        "id": "chat-1", "model": "codex/main", "codex_thread_id": "thread-1",
        "codex_account_id": "account-1",
        "context_usage": {"used_tokens": 1000, "context_window": 10000,
                          "source": "codex", "exact": True, "fresh": True},
    }
    frame._current_chat_state = chat
    frame.input_edit.SetFocus()
    wx_app.Yield()
    assert frame._show_chat_information()
    dialog = frame._chat_information_dialog
    old_rows = list(dialog.information_list.GetStrings())

    if identity_change == "chat":
        chat = dict(chat, id="chat-2")
        frame._current_chat_state = chat
    elif identity_change == "thread":
        chat["codex_thread_id"] = "thread-2"
    else:
        chat["codex_account_id"] = "account-2"
    chat["context_usage"] = {"used_tokens": 9000, "context_window": 10000,
                             "source": "codex", "exact": True, "fresh": True}

    frame._refresh_chat_information(chat)
    assert list(dialog.information_list.GetStrings()) == old_rows
    assert frame._show_chat_information()
    assert frame._chat_information_dialog is not dialog
    assert "9000" in frame._chat_information_dialog.information_list.GetString(0)
    frame._chat_information_dialog.Close()
    wx_app.Yield()


def test_menu_state_is_rechecked_when_model_changes_after_menu_opens(frame):
    frame.view_mode = "active"
    frame.selected_model = "codex/main"
    frame._current_chat_state = {"id": "chat-1", "model": "codex/main"}
    frame._on_chat_information_menu_open(SimpleNamespace(Skip=lambda: None))
    item = frame.GetMenuBar().FindItemById(int(frame._chat_information_menu_id))
    assert item.IsEnabled()

    frame.selected_model = "openai/gpt-5.2"
    frame._current_chat_state = {"id": "chat-1", "model": "openai/gpt-5.2"}
    assert not frame._show_chat_information()
    assert frame._chat_information_dialog is None


@pytest.mark.parametrize("reset_via_clear", [True, False])
def test_codex_thread_reset_discards_old_usage_until_new_thread_reports(frame, wx_app, monkeypatch, reset_via_clear):
    frame.Show()
    frame.view_mode = "active"
    frame.selected_model = "codex/main"
    frame.active_chat_id = "chat-1"
    frame.current_chat_id = "chat-1"
    frame.active_codex_thread_id = "thread-1"
    chat = {
        "id": "chat-1", "model": "codex/main", "codex_thread_id": "thread-1",
        "codex_turn_id": "turn-1",
        "turns": [{"question": "q", "model": "codex/main", "request_status": "done",
                   "codex_turn_id": "turn-1", "codex_thread_id": "thread-1"}],
        "context_usage": {"used_tokens": 5000, "context_window": 10000,
                          "source": "codex", "exact": True, "fresh": True},
    }
    frame._current_chat_state = chat
    frame.active_session_turns = chat["turns"]
    frame._pending_context_usage_by_turn[("chat-1", 0)] = dict(chat["context_usage"])
    monkeypatch.setattr(frame, "_save_state", lambda: None)
    monkeypatch.setattr(frame, "_defer_codex_state_save", lambda: None)
    frame.input_edit.SetFocus()
    wx_app.Yield()
    assert frame._show_chat_information()
    dialog = frame._chat_information_dialog
    assert "5000" in dialog.information_list.GetString(0)

    if reset_via_clear:
        frame._handle_codex_clear_command(chat)
        wx_app.Yield()
        assert dialog.identity[2] == ""
        assert dialog.information_list.GetString(0) == "当前上下文：暂不可用"
        frame._on_codex_event_for_chat(
            "chat-1", main.CodexEvent(type="token_count", thread_id="thread-1",
                                       usage={"used_tokens": 8000, "context_window": 10000,
                                              "source": "codex", "exact": True, "fresh": True}),
        )
        assert dialog.information_list.GetString(0) == "当前上下文：暂不可用"

    chat["turns"].append({"question": "q2", "model": "codex/main", "request_status": "pending",
                          "codex_turn_id": "turn-2",
                          "codex_context_generation": int(chat.get("codex_context_generation") or 0)})
    start_generation = int(chat.get("codex_context_generation") or 0)
    frame.active_turn_idx = 1
    frame._apply_codex_worker_thread_state(
        "chat-1", {"thread_id": "thread-2", "turn_id": "turn-2", "turn_idx": 1,
                   "context_generation": start_generation},
    )
    wx_app.Yield()
    assert chat["context_usage"] is None
    assert ("chat-1", 0) not in frame._pending_context_usage_by_turn
    assert dialog.identity[2] == "thread-2"
    assert dialog.information_list.GetString(0) == "当前上下文：暂不可用"

    frame._on_codex_event_for_chat(
        "chat-1", main.CodexEvent(type="token_count", thread_id="thread-1", turn_id="turn-1",
                                   usage={"used_tokens": 8000, "context_window": 10000,
                                          "source": "codex", "exact": True, "fresh": True}),
    )
    assert dialog.information_list.GetString(0) == "当前上下文：暂不可用"
    frame._on_codex_event_for_chat(
        "chat-1", main.CodexEvent(type="token_count", thread_id="thread-2", turn_id="turn-2",
                                   data={"turn_idx": 1, "context_generation": start_generation},
                                   usage={"used_tokens": 1000, "context_window": 10000,
                                          "source": "codex", "exact": True, "fresh": True}),
    )
    assert "1000" in dialog.information_list.GetString(0)
    dialog.Close()
    wx_app.Yield()


def test_codex_total_and_weekly_quota_rows_ignore_stale_reply(frame, wx_app, monkeypatch):
    frame.Show()
    frame.view_mode = "active"
    frame.selected_model = "codex/main"
    turn = {"question": "q", "model": "codex/main", "request_status": "done",
            "codex_turn_id": "turn-1", "codex_thread_id": "thread-1"}
    chat = {"id": "chat-1", "model": "codex/main", "codex_thread_id": "thread-1",
            "codex_turn_id": "turn-1", "codex_account_id": "account-1", "turns": [turn]}
    frame.active_chat_id = frame.current_chat_id = "chat-1"
    frame.active_codex_thread_id = "thread-1"
    frame.active_codex_turn_id = "turn-1"
    frame.active_session_turns = chat["turns"]
    frame._current_chat_state = chat
    monkeypatch.setattr(frame, "_defer_codex_state_save", lambda: None)
    frame.input_edit.SetFocus()
    wx_app.Yield()
    assert frame._show_chat_information()
    dialog = frame._chat_information_dialog
    dialog.information_list.SetSelection(1)
    dialog.information_list.SetFocus()
    identity = dialog.identity
    frame._chat_information_request = ("req-new", 2, identity)

    stale = {"chat_id": "chat-1", "identity": list(identity), "generation": 1,
             "account": {"account": {"type": "chatgpt", "id": "account-1"}},
             "rate_limits": {"rateLimits": {"limitId": "codex", "secondary": {
                 "windowDurationMins": 10080, "usedPercent": 25, "resetsAt": time.time() + 3600}}}}
    frame._on_codex_worker_message("chat-1", {"type": "chat_information", "id": "req-old", "payload": stale})
    assert dialog.information_list.GetString(5) == "Codex 周额度：暂不可用"

    fresh = dict(stale, generation=2)
    frame._on_codex_worker_message("chat-1", {"type": "chat_information", "id": "req-new", "payload": fresh})
    assert "剩余 75.0%" in dialog.information_list.GetString(5)
    assert "本地重置" in dialog.information_list.GetString(5)
    assert dialog.information_list.GetSelection() == 1
    assert main.wx.Window.FindFocus() is dialog.information_list

    frame._on_codex_event_for_chat("chat-1", main.CodexEvent(
        type="token_count", thread_id="thread-1", turn_id="turn-1",
        data={"turn_idx": 0, "context_generation": 0, "session_total_tokens": 789},
    ))
    assert dialog.information_list.GetString(1).startswith("会话累计 token：789（缓存，上次观测于 ")
    chat["codex_snapshot_error"] = True
    frame._refresh_chat_information(chat)
    assert "查询失败" in dialog.information_list.GetString(1)
    frame._on_codex_event_for_chat("chat-1", main.CodexEvent(
        type="token_count", thread_id="thread-1", turn_id="turn-1",
        data={"turn_idx": 0, "context_generation": 0, "session_total_tokens": 789}))
    assert "查询失败" not in dialog.information_list.GetString(1)
    frame._handle_codex_clear_command(chat)
    assert dialog.information_list.GetString(1) == "会话累计 token：暂不可用"
    frame._on_codex_event_for_chat("chat-1", main.CodexEvent(
        type="token_count", thread_id="thread-1", turn_id="turn-1",
        data={"turn_idx": 0, "context_generation": 0, "session_total_tokens": 999},
    ))
    assert dialog.information_list.GetString(1) == "会话累计 token：暂不可用"
    dialog.Close()
    wx_app.Yield()


def test_codex_quota_recalculates_cached_reset_after_local_week_changes(frame, wx_app, monkeypatch):
    clock = [datetime(2028, 12, 31, 23, 59)]

    class LocalClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock[0].astimezone(tz) if tz else clock[0]

    monkeypatch.setattr(chat_information, "datetime", LocalClock, raising=False)
    frame.Show()
    frame.view_mode = "active"
    frame.selected_model = "codex/main"
    frame.active_chat_id = frame.current_chat_id = "chat-1"
    chat = {"id": "chat-1", "model": "codex/main", "codex_account_id": "account-1",
            "codex_chat_information_account_owner": "account-1",
            "codex_weekly_quota_label": "Codex 周额度：剩余 50.0%，本地重置 2029-01-01 09:30:00"}
    frame._current_chat_state = chat
    request = []
    monkeypatch.setattr(frame, "_request_codex_chat_information", lambda *_a: request.append(True))
    assert frame._show_chat_information()
    dialog = frame._chat_information_dialog
    assert dialog.information_list.GetString(5) == "Codex 周额度：暂不可用"
    assert request == [True]

    identity = dialog.identity
    frame._chat_information_request = ("req-1", 1, identity)
    frame._on_codex_worker_message("chat-1", {"type": "chat_information", "id": "req-1", "payload": {
        "chat_id": "chat-1", "identity": list(identity), "generation": 1,
        "account": {"account": {"type": "chatgpt", "id": "account-1"}},
        "rate_limits": {"rateLimits": {"limitId": "codex",
            "primary": {"windowDurationMins": 300, "usedPercent": 25},
            "secondary": {"windowDurationMins": 10080, "usedPercent": 40,
                          "resetsAt": datetime(2029, 1, 1, 9, 30).timestamp()}}},
    }})
    frame._flush_codex_background_updates()
    saved = frame.chat_store.load_chat(chat["id"], include_execution_steps=False)
    assert saved["codex_weekly_quota"] == {"usedPercent": 40, "resetsAt": datetime(2029, 1, 1, 9, 30).timestamp()}
    assert list(dialog.information_list.GetStrings())[5:] == ["Codex 周额度：剩余 60.0%，本地重置 下周一 09点30分"]
    dialog.Close()
    wx_app.Yield()

    clock[0] = datetime(2029, 1, 1, 0, 0)
    assert frame._show_chat_information()
    dialog = frame._chat_information_dialog
    assert dialog.information_list.GetString(5) == "Codex 周额度：剩余 60.0%，本地重置 周一 09点30分"
    clock[0] = datetime(2029, 1, 1, 10, 0)
    dialog._on_refresh_timer(None)
    assert dialog.information_list.GetString(5) == "Codex 周额度：已过期"
    dialog.Close()
    wx_app.Yield()


def test_codex_information_account_states_and_identity_switch(frame, wx_app, monkeypatch):
    frame.Show()
    frame.view_mode = "active"
    frame.selected_model = "codex/main"
    chat = {"id": "chat-1", "model": "codex/main", "codex_thread_id": "thread-1",
            "codex_account_id": "account-1"}
    frame.active_chat_id = frame.current_chat_id = "chat-1"
    frame.active_codex_thread_id = "thread-1"
    frame._current_chat_state = chat
    monkeypatch.setattr(frame, "_defer_codex_state_save", lambda: None)
    assert frame._show_chat_information()
    dialog = frame._chat_information_dialog
    identity = dialog.identity

    frame._chat_information_request = ("req-1", 1, identity)
    payload = {"chat_id": "chat-1", "identity": list(identity), "generation": 1,
               "account": {"account": {"type": "apiKey", "id": "account-1"}},
               "rate_limits_error": "not available"}
    frame._on_codex_worker_message("chat-1", {"type": "chat_information", "id": "req-1", "payload": payload})
    assert dialog.information_list.GetString(5) == "Codex 周额度：API key 账号不适用"

    frame._chat_information_request = ("req-2", 2, identity)
    payload = dict(payload, generation=2, account={"account": None}, rate_limits_error="")
    frame._on_codex_worker_message("chat-1", {"type": "chat_information", "id": "req-2", "payload": payload})
    assert dialog.information_list.GetString(4) == "Codex 账号：未登录"
    assert dialog.information_list.GetString(5) == "Codex 周额度：未登录"

    current_rows = list(dialog.information_list.GetStrings())
    frame._chat_information_request = ("req-3", 3, dialog.identity)
    chat["codex_thread_id"] = "thread-2"
    payload = dict(payload, identity=list(dialog.identity), generation=3,
                   account={"account": {"type": "chatgpt", "id": "account-2"}})
    frame._on_codex_worker_message("chat-1", {"type": "chat_information", "id": "req-3", "payload": payload})
    assert list(dialog.information_list.GetStrings()) == current_rows
    closed_identity = dialog.identity
    saved_account_label = chat.get("codex_account_label")
    dialog.Close()
    wx_app.Yield()
    frame._chat_information_request = ("req-late", 4, closed_identity)
    frame._on_codex_worker_message("chat-1", {"type": "chat_information", "id": "req-late",
                                              "payload": dict(payload, identity=list(closed_identity), generation=4)})
    assert chat.get("codex_account_label") == saved_account_label


def test_first_codex_information_read_starts_worker_off_ui_thread(frame, wx_app, monkeypatch):
    monkeypatch.setattr(main.ChatFrame, "_request_codex_chat_information", _REAL_CODEX_INFORMATION_REQUEST)
    frame.Show()
    frame.view_mode = "active"
    frame.selected_model = "codex/main"
    frame.active_chat_id = frame.current_chat_id = "chat-1"
    frame.active_codex_thread_id = "thread-1"
    frame._current_chat_state = {"id": "chat-1", "model": "codex/main", "codex_thread_id": "thread-1"}
    monkeypatch.setattr(frame, "_defer_codex_state_save", lambda: None)
    started = threading.Event()
    release = threading.Event()
    calls = []

    class Client:
        def start(self):
            calls.append(threading.current_thread())
            started.set()
            assert release.wait(2)

        def read_chat_information(self, **payload):
            frame._on_codex_worker_message("chat-1", {
                "type": "chat_information", "id": "req-1", "payload": {
                    "chat_id": "chat-1", "identity": payload["identity"],
                    "generation": payload["generation"],
                    "account": {"account": {"type": "chatgpt", "id": "account-1"}},
                    "rate_limits": {"rateLimits": {"limitId": "codex", "primary": {
                        "windowDurationMins": 10080, "usedPercent": 20, "resetsAt": time.time() + 3600}}},
                },
            })
            return "req-1"

    monkeypatch.setattr(frame, "_get_or_create_codex_client", lambda *_args: Client())
    frame.input_edit.SetFocus()
    wx_app.Yield()
    assert frame._show_chat_information()
    dialog = frame._chat_information_dialog
    assert started.wait(1)
    assert calls[0] is not threading.main_thread()
    assert main.wx.Window.FindFocus() is dialog.information_list
    assert dialog.information_list.GetString(5) == "Codex 周额度：暂不可用"
    release.set()
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline and "剩余 80.0%" not in dialog.information_list.GetString(5):
        wx_app.Yield()
        time.sleep(0.01)
    assert "剩余 80.0%" in dialog.information_list.GetString(5)
    assert main.wx.Window.FindFocus() is dialog.information_list
    dialog.Close()
    wx_app.Yield()


def test_codex_account_switch_retires_old_thread_and_rejects_its_tokens(frame, wx_app, monkeypatch):
    frame.Show()
    frame.view_mode = "active"
    frame.selected_model = "codex/main"
    turns = [{"question": "q", "model": "codex/main", "request_status": "done",
              "codex_thread_id": "thread-1", "codex_turn_id": "turn-1"}]
    chat = {"id": "chat-1", "model": "codex/main", "codex_thread_id": "thread-1",
            "codex_turn_id": "turn-1", "codex_account_id": "account-A", "turns": turns,
            "codex_session_total_tokens": 500,
            "context_usage": {"used_tokens": 100, "context_window": 1000,
                              "source": "codex", "exact": True, "fresh": True}}
    frame.active_chat_id = frame.current_chat_id = "chat-1"
    frame.active_codex_thread_id = "thread-1"
    frame.active_codex_turn_id = "turn-1"
    frame.active_session_turns = turns
    frame._current_chat_state = chat
    monkeypatch.setattr(frame, "_defer_codex_state_save", lambda: None)
    assert frame._show_chat_information()
    dialog = frame._chat_information_dialog
    identity = dialog.identity
    frame._chat_information_request = ("req-switch", 1, identity)
    frame._on_codex_worker_message("chat-1", {"type": "chat_information", "id": "req-switch",
                                              "payload": {"chat_id": "chat-1", "identity": list(identity),
                                                          "generation": 1,
                                                          "account": {"account": {"type": "chatgpt", "id": "account-B"}},
                                                          "rate_limits": {"rateLimits": {}}}})
    assert chat["codex_thread_id"] == ""
    assert frame.active_codex_thread_id == ""
    assert dialog.information_list.GetString(1) == "会话累计 token：暂不可用"
    frame._on_codex_event_for_chat("chat-1", main.CodexEvent(
        type="token_count", thread_id="thread-1", turn_id="turn-1",
        data={"turn_idx": 0, "context_generation": 0, "session_total_tokens": 999},
        usage={"used_tokens": 900, "context_window": 1000,
               "source": "codex", "exact": True, "fresh": True},
    ))
    assert chat["codex_session_total_tokens"] is None
    assert chat["context_usage"] is None
    assert dialog.information_list.GetString(1) == "会话累计 token：暂不可用"
    dialog.Close()
    wx_app.Yield()


def test_kimi_status_snapshot_and_session_clear_keep_focus_and_reject_old_results(frame, wx_app, monkeypatch):
    frame.Show()
    frame.view_mode = "active"
    frame.selected_model = "kimi/main"
    chat = {"id": "chat-1", "model": "kimi/main", "kimi_session_id": "session-1",
            "kimi_account_id": "account-1", "turns": []}
    frame.active_chat_id = frame.current_chat_id = "chat-1"
    frame.active_kimi_session_id = "session-1"
    frame._current_chat_state = chat
    frame.active_session_turns = chat["turns"]
    monkeypatch.setattr(frame, "_defer_codex_state_save", lambda: None)
    monkeypatch.setattr(frame, "_save_state", lambda: None)
    frame.input_edit.SetFocus()
    wx_app.Yield()


    assert frame._show_chat_information()
    dialog = frame._chat_information_dialog
    dialog.information_list.SetSelection(1)
    dialog.information_list.SetFocus()
    identity = dialog.identity
    frame._kimi_information_requests["chat-1"] = {
        "generation": 1, "identity": identity, "context_revision": 0, "visible_only": True,
        "remaining": {"status", "snapshot"},
    }
    frame._apply_kimi_chat_information_result("chat-1", 1, identity, "status",
                                               {"context_tokens": 1000, "max_context_tokens": 4000}, False)
    frame._apply_kimi_chat_information_result("chat-1", 1, identity, "snapshot",
                                               {"session": {"usage": {"input_tokens": 700,
                                                                      "output_tokens": 200,
                                                                      "cache_read_tokens": 999}}}, False)
    assert "25.0%" in dialog.information_list.GetString(0)
    assert dialog.information_list.GetString(1).startswith("会话累计 token：900（缓存，上次观测于 ")
    assert dialog.information_list.GetSelection() == 1
    assert main.wx.Window.FindFocus() is dialog.information_list

    frame._kimi_information_requests["chat-1"] = {
        "generation": 2, "identity": identity, "context_revision": 0, "visible_only": True,
        "remaining": {"status", "snapshot"},
    }
    frame._apply_kimi_chat_information_result("chat-1", 2, identity, "status",
                                               {"context_tokens": 300}, False)
    assert "300 token，窗口未知" in dialog.information_list.GetString(0)
    frame._kimi_information_requests["chat-1"] = {
        "generation": 3, "identity": identity, "context_revision": 0, "visible_only": True,
        "remaining": {"status", "snapshot"},
    }
    frame._apply_kimi_chat_information_result("chat-1", 3, identity, "status", None, True)
    frame._apply_kimi_chat_information_result("chat-1", 3, identity, "snapshot",
                                               {"session": {"usage": {"input_tokens": 80,
                                                                      "output_tokens": 20}}}, False)
    assert "300 token，窗口未知" in dialog.information_list.GetString(0)
    assert "查询失败" in dialog.information_list.GetString(0)
    assert "上次观测于" in dialog.information_list.GetString(0)
    assert dialog.information_list.GetString(1).startswith("会话累计 token：100（缓存，上次观测于 ")
    frame._kimi_information_requests["chat-1"] = {
        "generation": 4, "identity": identity, "context_revision": 0, "visible_only": True,
        "remaining": {"status", "snapshot"},
    }
    frame._apply_kimi_chat_information_result("chat-1", 4, identity, "status",
                                               {"context_tokens": 200, "max_context_tokens": 1000}, False)
    frame._apply_kimi_chat_information_result("chat-1", 4, identity, "snapshot", None, True)
    assert "20.0%" in dialog.information_list.GetString(0)
    assert dialog.information_list.GetString(1).startswith("会话累计 token：100（缓存，上次观测于 ")
    assert "查询失败" in dialog.information_list.GetString(1)
    frame._kimi_information_requests["chat-1"] = {
        "generation": 5, "identity": identity, "context_revision": 0, "visible_only": True,
        "remaining": {"status", "snapshot"},
    }
    chat["kimi_session_id"] = "session-2"
    frame._apply_kimi_chat_information_result("chat-1", 5, identity, "snapshot",
                                               {"session": {"usage": {"input_tokens": 999,
                                                                      "output_tokens": 999}}}, False)
    assert chat["kimi_session_total_tokens"] is None
    chat["kimi_account_id"] = "account-1"
    frame._handle_kimi_clear_command(chat)
    assert dialog.information_list.GetString(1) == "会话累计 token：暂不可用"
    frame._apply_kimi_chat_information_result("chat-1", 2, identity, "snapshot",
                                               {"session": {"usage": {"input_tokens": 900,
                                                                      "output_tokens": 900}}}, False)
    assert chat["kimi_session_total_tokens"] is None
    dialog.Close()
    wx_app.Yield()


def test_same_thread_old_turn_token_cannot_replace_latest_usage(frame, monkeypatch):
    turns = [
        {"question": "old", "model": "codex/main", "request_status": "done",
         "codex_turn_id": "turn-1", "codex_thread_id": "thread-1",
         "codex_start_generation": 0},
        {"question": "new", "model": "codex/main", "request_status": "pending",
         "codex_turn_id": "turn-2", "codex_thread_id": "thread-1",
         "codex_start_generation": 0},
    ]
    chat = {"id": "chat-1", "model": "codex/main", "codex_thread_id": "thread-1",
            "codex_turn_id": "turn-2", "turns": turns}
    frame.active_chat_id = "chat-1"
    frame.current_chat_id = "chat-1"
    frame.active_codex_thread_id = "thread-1"
    frame.active_codex_turn_id = "turn-2"
    frame.active_turn_idx = 1
    frame.active_session_turns = turns
    frame._current_chat_state = chat
    monkeypatch.setattr(frame, "_save_state", lambda: None)

    old_event = main.CodexEvent(type="token_count", thread_id="thread-1", turn_id="turn-1",
                                data={"turn_idx": 0, "context_generation": 0},
                                usage={"used_tokens": 9000, "context_window": 10000,
                                       "source": "codex", "exact": True, "fresh": True})
    frame._on_codex_event_for_chat("chat-1", old_event)
    assert chat.get("context_usage") is None
    assert ("chat-1", 1) not in frame._pending_context_usage_by_turn

    new_event = main.CodexEvent(type="token_count", thread_id="thread-1", turn_id="turn-2",
                                data={"turn_idx": 1, "context_generation": 0},
                                usage={"used_tokens": 1000, "context_window": 10000,
                                       "source": "codex", "exact": True, "fresh": True})
    frame._on_codex_event_for_chat("chat-1", new_event)
    assert frame._pending_context_usage_by_turn[("chat-1", 1)]["used_tokens"] == 1000
    turns[1]["request_status"] = "done"
    frame._on_codex_event_for_chat("chat-1", main.CodexEvent(
        type="token_count", thread_id="thread-1",
        data={"turn_idx": 1, "context_generation": 0}, usage=new_event.usage,
    ))
    assert chat["context_usage"]["used_tokens"] == 1000


def test_early_codex_usage_survives_ack_but_not_clear_generation(frame, wx_app, monkeypatch):
    frame.Show()
    frame.view_mode = "active"
    frame.selected_model = "codex/main"
    frame.active_chat_id = "chat-1"
    frame.current_chat_id = "chat-1"
    chat = {"id": "chat-1", "model": "codex/main", "turns": [
        {"question": "q1", "model": "codex/main", "request_status": "pending",
         "codex_context_generation": 0},
    ]}
    frame._current_chat_state = chat
    frame.active_session_turns = chat["turns"]
    frame.active_turn_idx = 0
    monkeypatch.setattr(frame, "_save_state", lambda: None)
    monkeypatch.setattr(frame, "_defer_codex_state_save", lambda: None)
    assert frame._show_chat_information()
    dialog = frame._chat_information_dialog
    first_usage = {"used_tokens": 1000, "context_window": 10000,
                   "source": "codex", "exact": True, "fresh": True}
    frame._on_codex_event_for_chat(
        "chat-1", main.CodexEvent(type="token_count", thread_id="thread-1", turn_id="turn-1",
                                   data={"turn_idx": 0, "context_generation": 0}, usage=first_usage),
    )
    assert ("chat-1", 0) in frame._pending_context_usage_by_turn
    assert "1000" in dialog.information_list.GetString(0)

    frame._apply_codex_worker_thread_state("chat-1", {"thread_id": "thread-1", "turn_id": "turn-1", "turn_idx": 0,
                                                       "context_generation": 0})
    assert ("chat-1", 0) in frame._pending_context_usage_by_turn
    assert "1000" in dialog.information_list.GetString(0)

    frame._handle_codex_clear_command(chat)
    wx_app.Yield()
    assert dialog.information_list.GetString(0) == "当前上下文：暂不可用"
    frame._apply_codex_worker_thread_state(
        "chat-1", {"thread_id": "thread-1", "turn_id": "turn-1", "turn_idx": 0,
                   "context_generation": 0},
    )
    assert chat["codex_thread_id"] == ""
    frame._on_codex_event_for_chat(
        "chat-1", main.CodexEvent(type="token_count", thread_id="thread-1", turn_id="turn-1",
                                   data={"turn_idx": 0, "context_generation": 0}, usage=first_usage),
    )
    assert dialog.information_list.GetString(0) == "当前上下文：暂不可用"

    chat["turns"].append({"question": "q2", "model": "codex/main", "request_status": "pending",
                          "codex_context_generation": chat["codex_context_generation"]})
    frame.active_turn_idx = 1
    frame._on_codex_event_for_chat(
        "chat-1", main.CodexEvent(type="token_count", thread_id="thread-1", turn_id="turn-1",
                                   data={"turn_idx": 1, "context_generation": 0}, usage=first_usage),
    )
    assert ("chat-1", 1) not in frame._pending_context_usage_by_turn
    frame._on_codex_event_for_chat(
        "chat-1", main.CodexEvent(type="token_count", thread_id="thread-2", turn_id="turn-2",
                                   data={"turn_idx": 1, "context_generation": chat["codex_context_generation"]}, usage=first_usage),
    )
    assert ("chat-1", 1) in frame._pending_context_usage_by_turn
    frame._apply_codex_worker_thread_state("chat-1", {"thread_id": "thread-2", "turn_id": "turn-2", "turn_idx": 1,
                                                       "context_generation": chat["codex_context_generation"]})
    assert ("chat-1", 1) in frame._pending_context_usage_by_turn
    assert "1000" in dialog.information_list.GetString(0)
    dialog.Close()
    wx_app.Yield()

def test_kimi_completion_refresh_starts_only_for_visible_information(frame, wx_app, monkeypatch):
    monkeypatch.setattr(main.ChatFrame, "_request_kimi_chat_information", _REAL_KIMI_INFORMATION_REQUEST)
    frame.Show()
    frame.view_mode = "active"
    frame.selected_model = "kimi/main"
    frame.active_chat_id = frame.current_chat_id = "chat-1"
    chat = {"id": "chat-1", "model": "kimi/main", "kimi_session_id": "session-1"}
    frame._current_chat_state = chat
    calls = []

    class ImmediateThread:
        def __init__(self, target=None, daemon=None):
            self.target = target

        def start(self):
            self.target()

    class Client:
        def start(self):
            calls.append("start")

        def get_status(self, session_id):
            calls.append(("status", session_id))
            return {"context_tokens": 2, "max_context_tokens": 10}

        def get_snapshot(self, session_id):
            calls.append(("snapshot", session_id))
            return {"session": {"usage": {"input_tokens": 3, "output_tokens": 4}}}

    monkeypatch.setattr(main.threading, "Thread", ImmediateThread)
    monkeypatch.setattr(frame, "_ensure_kimi_client", lambda: Client())
    frame._request_kimi_chat_information(chat, "kimi/main", visible_only=True)
    assert calls == []
    assert frame._show_chat_information()
    wx_app.Yield()
    calls.clear()
    frame._request_kimi_chat_information(chat, "kimi/main", visible_only=True)
    wx_app.Yield()
    assert calls == ["start", ("status", "session-1"), ("snapshot", "session-1")]
    assert frame._chat_information_dialog.information_list.GetString(1).startswith("会话累计 token：7（缓存，上次观测于 ")
    frame._chat_information_dialog.Close()
    wx_app.Yield()


def test_kimi_live_status_wins_over_older_panel_status_reply(frame, wx_app):
    frame.Show()
    frame.view_mode = "active"
    frame.selected_model = "kimi/main"
    frame.active_chat_id = frame.current_chat_id = "chat-1"
    frame.active_kimi_session_id = "session-1"
    turn = {"question": "q", "model": "kimi/main", "request_status": "done", "kimi_turn_id": "turn-1"}
    chat = {"id": "chat-1", "model": "kimi/main", "kimi_session_id": "session-1", "turns": [turn]}
    frame._current_chat_state = chat
    frame.active_session_turns = chat["turns"]
    frame.active_turn_idx = 0
    assert frame._show_chat_information()
    dialog = frame._chat_information_dialog
    identity = dialog.identity
    frame._kimi_information_requests["chat-1"] = {
        "generation": 1, "identity": identity, "context_revision": 0,
        "visible_only": True, "remaining": {"status", "snapshot"},
    }

    frame._on_kimi_event_for_chat("chat-1", main.CodexEvent(
        type="thread_status_changed", thread_id="session-1", turn_id="turn-1",
        usage={"context_tokens": 100, "max_context_tokens": 1000},
    ))
    assert "10.0%" in dialog.information_list.GetString(0)
    frame._apply_kimi_chat_information_result("chat-1", 1, identity, "status",
                                               {"context_tokens": 900, "max_context_tokens": 1000}, False)
    assert "10.0%" in dialog.information_list.GetString(0)
    frame._apply_kimi_chat_information_result("chat-1", 1, identity, "snapshot",
                                               {"session": {"usage": {"input_tokens": 3, "output_tokens": 4}}}, False)
    assert dialog.information_list.GetString(1).startswith("会话累计 token：7（缓存，上次观测于 ")
    dialog.Close()
    wx_app.Yield()


def test_kimi_old_session_status_cannot_replace_current_session_usage(frame, wx_app):
    frame.Show()
    frame.view_mode = "active"
    frame.selected_model = "kimi/main"
    frame.active_chat_id = frame.current_chat_id = "chat-1"
    frame.active_kimi_session_id = "session-2"
    turns = [
        {"question": "old", "model": "kimi/main", "request_status": "done",
         "kimi_session_id": "session-1", "kimi_turn_id": "turn-1"},
        {"question": "new", "model": "kimi/main", "request_status": "done",
         "kimi_session_id": "session-2", "kimi_turn_id": "turn-2"},
    ]
    chat = {"id": "chat-1", "model": "kimi/main", "kimi_session_id": "session-2", "turns": turns}
    frame._current_chat_state = chat
    frame.active_session_turns = turns
    frame.active_turn_idx = 1
    assert frame._show_chat_information()
    dialog = frame._chat_information_dialog

    frame._on_kimi_event_for_chat("chat-1", main.CodexEvent(
        type="thread_status_changed", thread_id="session-2", turn_id="turn-2",
        usage={"context_tokens": 100, "max_context_tokens": 1000},
    ))
    revision = chat.get("kimi_context_revision")
    assert "10.0%" in dialog.information_list.GetString(0)
    frame._on_kimi_event_for_chat("chat-1", main.CodexEvent(
        type="thread_status_changed", thread_id="session-1", turn_id="turn-1",
        usage={"context_tokens": 900, "max_context_tokens": 1000},
    ))
    assert chat.get("kimi_context_revision") == revision
    assert "10.0%" in dialog.information_list.GetString(0)
    dialog.Close()
    wx_app.Yield()


@pytest.mark.parametrize('model', ['codex/main', 'kimi/main'])
@pytest.mark.parametrize('retire', ['', 'close', 'owner'])
@pytest.mark.parametrize('failed', [False, True])
def test_full_refresh_queued_behind_context_request(frame, wx_app, monkeypatch, model, retire, failed):
    frame.Show()
    frame.view_mode = 'active'
    frame.selected_model = model
    frame.active_chat_id = frame.current_chat_id = 'review-info'
    chat = {'id': 'review-info', 'model': model, 'codex_thread_id': 'native', 'kimi_session_id': 'native'}
    frame._current_chat_state = chat
    assert frame._show_chat_information()
    dialog = frame._chat_information_dialog
    callbacks = []
    calls = []
    monkeypatch.setattr(frame, '_defer_codex_state_save', lambda: None)
    monkeypatch.setattr(frame, '_call_after_if_alive', lambda func, *args: callbacks.append((func, args)))
    class Client:
        def start(self):
            pass
        def read_chat_information(self, **payload):
            calls.append(payload)
        def get_status(self, session):
            calls.append('status')
            if failed:
                raise RuntimeError('offline')
            return {'context_tokens': 12, 'max_context_tokens': 100}
        def get_snapshot(self, session):
            calls.append('snapshot')
            return {}
    if model.startswith('codex'):
        monkeypatch.setattr(main.ChatFrame, '_request_codex_chat_information', _REAL_CODEX_INFORMATION_REQUEST)
        monkeypatch.setattr(frame, '_get_or_create_codex_client', lambda *_a: Client())
    else:
        monkeypatch.setattr(main.ChatFrame, '_request_kimi_chat_information', _REAL_KIMI_INFORMATION_REQUEST)
        monkeypatch.setattr(frame, '_ensure_kimi_client', lambda: Client())
    def wait_for(predicate):
        deadline = time.monotonic() + 2
        while not predicate() and time.monotonic() < deadline:
            time.sleep(.005)
        assert predicate()
    dialog._on_context_timer(None)
    wait_for(lambda: len(calls) == 1)
    dialog._on_refresh_timer(None)
    dialog._on_refresh_timer(None)
    assert len(calls) == 1
    if retire == 'close':
        dialog.Close()
        wx_app.Yield()
    elif retire == 'owner':
        chat['codex_thread_id' if model.startswith('codex') else 'kimi_session_id'] = 'replacement'
    if model.startswith('codex'):
        payload = calls[0]
        if failed:
            frame._fail_codex_chat_information_request(payload['generation'], tuple(payload['identity']))
        else:
            frame._apply_codex_chat_information('review-info', {}, dict(payload, native_usage={}))
        if not retire:
            wait_for(lambda: len(calls) == 2)
            assert calls[0]['context_only'] is True and calls[1]['context_only'] is False
            frame._apply_codex_chat_information('review-info', {}, dict(calls[1], native_usage={}))
    else:
        wait_for(lambda: len(callbacks) >= 1)
        func, args = callbacks.pop(0)
        func(*args)
        if not retire:
            wait_for(lambda: len(calls) == 3 and len(callbacks) == 2)
            for func, args in list(callbacks):
                func(*args)
            assert calls == ['status', 'status', 'snapshot']
    assert len(calls) == (1 if retire else (2 if model.startswith('codex') else 3))
    if not retire:
        dialog.Close()
        wx_app.Yield()
