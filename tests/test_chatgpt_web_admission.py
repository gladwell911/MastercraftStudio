import json
import sqlite3
import time

import wx
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from types import SimpleNamespace

import pytest

from chat_store import CHATGPT_WEB_MODEL_ID, ChatStore, StaleWebSnapshot, V2_MIGRATION_KEY
from mc_frame_remote_routes import RemoteRoutesMixin


@pytest.fixture
def store(tmp_path):
    result = ChatStore(tmp_path / "admission.db")
    result.initialize()
    result.upsert_chat({"id": "web", "model": CHATGPT_WEB_MODEL_ID})
    return result


def payload(**changes):
    return {"chat_id": "web", "device_id": "phone", "client_send_id": "send",
            "revision": 1, "model": CHATGPT_WEB_MODEL_ID, "text": "  hello\n",
            "tool_settings": {"model": "thinking", "effort": "high"}, **changes}


def message(store, **changes):
    frame = SimpleNamespace(chat_store=store, _chat_store_enabled=True, _clear_pending_for=lambda owner: False,
                            _show_admitted_web_turn=lambda receipt: None)
    return RemoteRoutesMixin._remote_api_message_ui(frame, payload(**changes))


def assert_receipt(receipt, request, index):
    assert receipt["accepted"] is True
    assert receipt["turn_index"] == index
    assert receipt["turn_id"]
    for field in ("chat_id", "device_id", "client_send_id", "revision"):
        assert receipt[field] == request[field]


def test_independent_connections_and_restart_recover_one_receipt(store):
    barrier = Barrier(6)

    def submit(_):
        peer = ChatStore(store.db_path)
        barrier.wait(timeout=10)
        return message(peer)

    with ThreadPoolExecutor(max_workers=6) as pool:
        responses = list(pool.map(submit, range(6)))
    store = ChatStore(store.db_path)
    store.initialize()
    status, receipt = message(store)
    assert status == 200
    assert responses == [(status, receipt)] * 6
    turn, = store.load_turns("web")
    assert turn["request_status"] == "queued"
    assert turn["question"] == "  hello\n"
    assert turn["tool_settings"] == {"tool": "chatgpt_web", "model": "thinking", "effort": "high"}
    assert_receipt(receipt, payload(), 0)
    assert receipt["turn_id"] == store.canonical_turn_id("web", legacy_turn_index=0)


@pytest.mark.parametrize("changed", [
    {"text": "hello"},
    {"tool_settings": {"model": "pro", "effort": "high"}},
    {"tool_settings": {"model": "thinking", "effort": "low"}},
    {"model": "kimi/main"},
])
def test_conflict_keeps_original_receipt_and_history(store, changed):
    original = message(store)
    history = store.load_turns("web")
    status, response = message(store, **changed)
    assert status == 409 and response["error"]
    assert message(store) == original
    assert store.load_turns("web") == history


def test_receipt_write_failure_rolls_back_turn_and_canonical_identity(store):
    with sqlite3.connect(store.db_path) as db:
        db.execute("CREATE TRIGGER fail BEFORE INSERT ON chatgpt_web_requests "
                   "BEGIN SELECT RAISE(ABORT,'simulated failure'); END")
    assert message(store)[0] == 503
    with sqlite3.connect(store.db_path) as db:
        for table in ("turns", "canonical_turns", "canonical_messages", "chatgpt_web_requests"):
            assert db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0
        db.execute("DROP TRIGGER fail")
    assert message(store)[1]["turn_index"] == 0


def test_owner_scope_and_late_requests(store):
    store.upsert_chat({"id": "other", "model": CHATGPT_WEB_MODEL_ID})
    store.upsert_chat({"id": "regular", "model": "kimi/main"})
    first = message(store)[1]
    assert message(store, chat_id="other")[1]["turn_index"] == 0
    other_device = payload(device_id="another-phone")
    assert_receipt(message(store, device_id="another-phone")[1], other_device, 1)
    assert message(store, chat_id="regular")[0] == 409
    assert store.count_turns("regular") == 0

    operation = store.begin_clear_operation("web", idempotency_key="clear")
    assert message(store)[0] == 409
    assert store.count_turns("web") == 0
    status, fresh = message(store, revision=operation["revision"])
    assert status == 200 and fresh["turn_id"] != first["turn_id"]
    store.delete_chat("web")
    assert message(store, revision=operation["revision"])[0] == 409
    assert store.load_chat("web") is None
    assert store.count_turns("web") == 0


@pytest.mark.parametrize("payload", [
    {"chat_id": ""}, {"client_send_id": None}, {"device_id": ""},
    {"revision": None}, {"revision": True}, {"revision": 2**63}, {"text": []}, {"text": " "},
    {"tool_settings": {"model": "thinking"}}, {"tool_settings": {"model": [], "effort": "high"}},
])
def test_invalid_request_never_touches_history(store, payload):
    assert message(store, **payload)[0] == 400
    assert store.count_turns("web") == 0


def test_additive_schema_tolerates_duplicate_legacy_ids(store):
    legacy = [{"client_send_id": "send", "question": text} for text in ("one", "two")]
    store.replace_turns("web", legacy)
    with sqlite3.connect(store.db_path) as db:
        db.execute("DROP TABLE chatgpt_web_requests")
        original = db.execute("SELECT payload_json FROM turns ORDER BY turn_index").fetchall()
    store = ChatStore(store.db_path)
    store.initialize()
    assert message(store)[1]["turn_index"] == 2
    with sqlite3.connect(store.db_path) as db:
        assert db.execute("SELECT payload_json FROM turns WHERE turn_index<2 ORDER BY turn_index").fetchall() == original


@pytest.mark.parametrize("suffix", [False, True])
def test_old_snapshot_keeps_receipts_and_allows_same_turn_update(store, suffix):
    write = store.replace_turns_from if suffix else store.replace_turns
    first = message(store)
    second = message(store, client_send_id="two", text="second")
    rows = store.load_turns("web")
    write("web", [])
    write("web", [dict(rows[1], question="wrong slot")])
    assert store.load_turns("web") == rows
    done = dict(rows[0], answer_md="answer", request_status="done")
    write("web", [done])
    write("web", rows)
    assert store.load_turns("web")[0]["request_status"] == "done"
    reopened = ChatStore(store.db_path)
    assert message(reopened) == first
    assert message(reopened, client_send_id="two", text="second") == second
    assert reopened.canonical_turn_id("web", legacy_turn_index=1) == second[1]["turn_id"]
    store.begin_clear_operation("web", idempotency_key="clear")
    write("web", rows)
    assert store.count_turns("web") == 0
    store.delete_chat("web")
    write("web", rows)
    assert store.count_turns("web") == 0


def test_dangling_receipt_is_not_acknowledged(store):
    message(store)
    with sqlite3.connect(store.db_path) as db:
        db.execute("DELETE FROM turns WHERE chat_id='web'")
    assert message(store)[0] == 409


def test_mixed_legacy_snapshot_preserves_canonical_identity_and_new_final_metadata(store):
    store.replace_turns("web", [{"question": "legacy"}])
    with sqlite3.connect(store.db_path) as db:
        db.execute("UPDATE turns SET payload_json=json_set(payload_json,'$.model',?)", (CHATGPT_WEB_MODEL_ID,))
    receipt = message(store)
    legacy, accepted = store.load_turns("web")
    done = dict(accepted, request_status="done", answer_md="answer")
    store.replace_turns("web", [legacy, done])
    store.replace_turns_from("web", [dict(done, provider_message_id="original")], start_index=1)
    store.replace_turns_from("web", [done], start_index=1)
    store.replace_turns_from("web", [dict(done, provider_message_id="conflicting")], start_index=1)
    assert store.load_turns("web")[1]["provider_message_id"] == "original"
    assert message(store) == receipt

    with sqlite3.connect(store.db_path) as db:
        assert db.execute("SELECT provider_message_id FROM canonical_messages "
                          "WHERE chat_id='web' AND role='assistant' AND legacy_turn_index=1").fetchone() == ("original",)


@pytest.mark.parametrize("field,value", [("question", "changed"), ("tool_settings", {"model": "pro"})])
def test_replay_requires_actual_persisted_payload(store, field, value):
    assert message(store)[0] == 200
    with sqlite3.connect(store.db_path) as db:
        turn = json.loads(db.execute("SELECT payload_json FROM turns").fetchone()[0])
        turn[field] = value
        db.execute("UPDATE turns SET payload_json=?", (json.dumps(turn),))
    assert message(store)[0] == 409


@pytest.mark.parametrize("start", [0, 1])
def test_generation_and_slot_merge(store, start):
    store.replace_turns("web", [{"question": "prefix"}])
    message(store)
    prefix, queued = store.load_turns("web")
    old = [prefix, queued, {"question": "old tail"}]
    current = [prefix, dict(queued, request_status="done", answer_md="answer"),
               dict(queued, request_status="failed"), {"question": "valid tail"}]
    store.replace_turns_from("web", current[start:], start_index=start, snapshot_revision=1)
    rows = store.load_turns("web")
    assert [row["question"] for row in rows] == ["prefix", queued["question"], "valid tail"]
    assert rows[1]["answer_md"] == "answer"
    revision = store.begin_clear_operation("web", idempotency_key="clear")["revision"]
    message(store, revision=revision, text="fresh")
    with pytest.raises(StaleWebSnapshot):
        store.replace_turns_from("web", old[start:], start_index=start, snapshot_revision=1)
    assert [r["question"] for r in store.load_turns("web")] == ["fresh"]


def test_attachment_claim_cannot_accept_a_displaced_slot(store):
    scope = ("pair", "phone", "web", "attachment", 1)
    store.remote_attachment_send(scope, reserve=True)
    assert store.claim_remote_attachment_send(scope, "fingerprint")
    message(store)
    with pytest.raises(ValueError, match="attachment_send_expired"):
        store.replace_turns_from("web", [{"question": "attachment", "client_send_id": "attachment",
                                          "remote_attachment_source": ["pair", "phone"]}], attachment_scope=scope)
    assert store.remote_attachment_send(scope)["state"] == "starting"
    assert store.load_turns("web")[0]["client_send_id"] == "send"


def setup_active(frame, store):
    frame.chat_store = store
    frame._chat_store_enabled = True
    frame.active_chat_id = frame.current_chat_id = "web"
    frame._current_chat_state = store.load_chat("web")
    frame.active_session_turns = frame._current_chat_state["turns"]
    frame._render_answer_list()


def test_public_route_lock_and_pending_clear(frame, store):
    setup_active(frame, store)
    with sqlite3.connect(store.db_path) as writer:
        writer.execute("BEGIN IMMEDIATE")
        start = time.monotonic()
        assert frame._remote_api_message(payload())[0] == 503
        assert time.monotonic() - start < 1
    frame._shortcut_clear_pending = {"web": object()}
    assert frame._remote_api_message(payload()) == (409, {"accepted": False, "error": "clear_context_pending"})
    assert store.count_turns("web") == 0


def test_public_route_updates_screen_and_remote_readers(frame, store):
    setup_active(frame, store)
    frame.input_edit.SetValue("draft")
    frame._remote_api_state_ui({"chat_id": "web"})
    assert frame._remote_api_history_read_ui({"chat_id": "web"})[1]["chat"]["turn_count"] == 0
    frame.Show()
    frame.input_edit.SetFocus()
    focus = wx.Window.FindFocus()
    requests = [payload(), payload(), payload(device_id="laptop", text="second")]
    for request, index in zip(requests, (0, 0, 1)):
        status, receipt = frame._remote_api_message(request)
        assert status == 200
        assert_receipt(receipt, request, index)
        read = frame._remote_api_history_read_ui({"chat_id": "web"})[1]["chat"]
        state = frame._remote_api_state_ui({"chat_id": "web"})[1]
        assert read["turn_count"] == state["turn_count"] == index + 1
        for snapshot in [read, state]:
            turn = snapshot["turns"][index]
            assert turn["question"] == request["text"]
            assert turn["request_status"] == "queued"
            for key in ("revision", "device_id", "client_send_id"):
                assert turn[key] == request[key]
        assert request["text"].strip() in [row.strip() for row in frame.answer_list.GetStrings()]
        assert frame.input_edit.GetValue() == "draft"
        assert wx.Window.FindFocus() == focus
    frame.Hide()


@pytest.mark.parametrize("close", [False, True])
def test_captured_failed_turn_does_not_publish_after_clear(frame, store, close):
    store.set_meta(V2_MIGRATION_KEY, "enable-v2")
    message(store)
    setup_active(frame, store)
    frame.active_session_turns[0].update(request_status="failed", request_error="expired")
    frame.active_session_turns.append({"question": "expired ordinary tail"})
    frame._chat_turn_dirty_from["web"] = 0
    frame._remote_nats_transport = SimpleNamespace(protocol_version=2, subjects=SimpleNamespace(pair_id="pair"))
    frame._close_pair_id = frame._close_publication_pair = "pair"
    batch = frame._capture_close_write_batch() if close else None
    fresh = store.begin_clear_operation("web", idempotency_key="clear")["revision"]
    message(store, revision=fresh, text="new")
    if close:
        frame._write_close_batch(batch)
    else:
        frame._persist_chat_history_to_store()
        assert frame._chat_turn_dirty_from["web"] == 0
    assert [row["question"] for row in store.load_turns("web")] == ["new"]
    with sqlite3.connect(store.db_path) as db:
        assert not db.execute("SELECT 1 FROM publication_outbox JOIN durable_facts USING(event_id) "
                              "WHERE durable_facts.kind='failed'").fetchall()


@pytest.mark.parametrize("close", [False, True])
def test_saved_history_publication_does_not_bind_to_reused_slot(frame, store, monkeypatch, close):
    store.set_meta(V2_MIGRATION_KEY, "enable-v2")
    message(store)
    setup_active(frame, store)
    frame.active_session_turns[0].update(request_status="failed", request_error="expired")
    frame._chat_turn_dirty_from["web"] = 0
    frame._remote_nats_transport = SimpleNamespace(protocol_version=2, subjects=SimpleNamespace(pair_id="pair"))
    frame._close_pair_id = frame._close_publication_pair = "pair"
    peer = ChatStore(store.db_path)
    replace = store.replace_turns_from

    def replace_then_clear(*args, **kwargs):
        saved = replace(*args, **kwargs)
        clear = peer.begin_clear_operation("web", idempotency_key="clear", pair_id="pair")
        peer.transition_clear_operation(clear["operation_id"], "completed_clear_only")
        peer.replace_turns_from("web", [{"question": "replacement", "client_send_id": "replacement"}])
        return saved

    monkeypatch.setattr(store, "replace_turns_from", replace_then_clear)
    if close:
        frame._write_close_batch(frame._capture_close_write_batch())
    else:
        frame._persist_chat_history_to_store()
    assert [row["question"] for row in store.load_turns("web")] == ["replacement"]
    with sqlite3.connect(store.db_path) as db:
        assert not db.execute("SELECT kind FROM publication_outbox JOIN durable_facts USING(event_id) "
                              "WHERE kind IN ('failed', 'execution_entry')").fetchall()

@pytest.mark.parametrize("hydrated", [False, True])
def test_admission_to_another_chat_preserves_active_draft(frame, store, hydrated):
    store.upsert_chat({"id": "other", "model": CHATGPT_WEB_MODEL_ID})
    setup_active(frame, store)
    frame.archived_chats = [store.load_chat("other") if hydrated else store.load_chat_summary("other")]
    frame.input_edit.SetValue("active draft")
    request = payload(chat_id="other")
    for _ in range(2):
        status, receipt = frame._remote_api_message(request)
        assert status == 200
        assert_receipt(receipt, request, 0)
        chat = frame._remote_api_history_read_ui({"chat_id": "other"})[1]["chat"]
        assert [turn["question"] for turn in chat["turns"]] == [request["text"]]
    assert frame.active_chat_id == frame.current_chat_id == "web"
    assert frame.active_session_turns == []
    assert frame.input_edit.GetValue() == "active draft"


@pytest.mark.parametrize("close", [False, True])
def test_only_committed_suffix_enters_outbox(frame, store, close):
    store.set_meta(V2_MIGRATION_KEY, "enable-v2")
    store.replace_turns("web", [{"question": "prefix"}])
    message(store)
    setup_active(frame, store)
    accepted = frame.active_session_turns[1]
    accepted.update(request_status="done", answer_md="valid final")
    frame.active_session_turns.append(dict(accepted, client_send_id="bad", request_status="failed",
                                          request_error="bogus failure"))
    frame._mark_chat_turns_dirty("web", 1)
    frame._remote_nats_transport = SimpleNamespace(protocol_version=2, subjects=SimpleNamespace(pair_id="pair"))
    frame._close_pair_id = frame._close_publication_pair = "pair"
    if close:
        frame._write_close_batch(frame._capture_close_write_batch())
    else:
        frame._persist_chat_history_to_store()
    prefix, done = store.load_turns("web")
    assert prefix["question"] == "prefix"
    assert done["answer_md"] == "valid final"
    with sqlite3.connect(store.db_path) as db:
        facts = db.execute("SELECT kind FROM publication_outbox JOIN durable_facts USING(event_id) "
                           "WHERE durable_facts.chat_id='web'").fetchall()
        assert ("assistant_final",) in facts
        assert ("failed",) not in facts

def test_dirty_archives_use_their_own_snapshot_generations(frame, store):
    setup_active(frame, store)
    store.upsert_chat({"id": "old", "model": CHATGPT_WEB_MODEL_ID})
    store.upsert_chat({"id": "current", "model": CHATGPT_WEB_MODEL_ID})
    message(store, chat_id="old")
    stale = store.load_chat("old")
    store.begin_clear_operation("old", idempotency_key="clear")
    rev = store.begin_clear_operation("current", idempotency_key="clear")["revision"]
    message(store, chat_id="current", revision=rev)
    current = store.load_chat("current")
    current["turns"][0].update(request_status="done", answer_md="archived final")
    frame.archived_chats = [stale, current]
    frame._chat_turn_dirty_from.update(old=0, current=0)
    frame._persist_chat_history_to_store()
    assert not store.load_turns("old")
    assert store.load_turns("current")[0]["answer_md"] == "archived final"
    assert frame._chat_turn_dirty_from == {"old": 0}


@pytest.mark.parametrize("target", ["failed", "execution_entry", "assistant_final"])
def test_outbox_transaction_rechecks_saved_identity(frame, store, monkeypatch, target):
    store.set_meta(V2_MIGRATION_KEY, "enable-v2")
    message(store)
    setup_active(frame, store)
    frame.active_session_turns[0].update(request_status="failed" if target == "failed" else "done",
                                         request_error="old failure", answer_md="old answer")
    frame._mark_chat_turns_dirty("web", 0)
    frame._remote_nats_transport = SimpleNamespace(protocol_version=2, subjects=SimpleNamespace(pair_id="pair"))
    peer = ChatStore(store.db_path)
    original = store.commit_message_notification_fact if target == "assistant_final" else store.commit_durable_fact
    crossed = []

    def interleave(**kwargs):
        kind = kwargs.get("notification_kind") or kwargs["envelope"]["kind"]
        if kind == target and not crossed:
            crossed.append(kind)
            peer.begin_clear_operation("web", idempotency_key="clear")
            peer.replace_turns_from("web", [{"question": "replacement", "request_status": "done",
                                            "answer_md": "new answer"}])
        return original(**kwargs)

    monkeypatch.setattr(store, original.__name__, interleave)
    frame._persist_chat_history_to_store()
    assert crossed == [target]
    with sqlite3.connect(store.db_path) as db:
        assert not db.execute("SELECT 1 FROM publication_outbox JOIN durable_facts USING(event_id) "
                              "WHERE revision=2 AND kind IN ('failed','execution_entry','assistant_final')").fetchall()

@pytest.mark.parametrize("close", [False, True])
def test_web_failure_facts_distinguish_devices_with_same_send_id(frame, store, close):
    store.set_meta(V2_MIGRATION_KEY, "enable-v2")
    for device in ("one", "two"):
        assert message(store, device_id=device)[0] == 200
    setup_active(frame, store)
    for turn in frame.active_session_turns:
        turn.update(request_status="failed", request_error=turn["device_id"])
    frame._mark_chat_turns_dirty("web", 0)
    frame._remote_nats_transport = SimpleNamespace(protocol_version=2, subjects=SimpleNamespace(pair_id="pair"))
    frame._close_pair_id = frame._close_publication_pair = "pair"
    if close:
        frame._write_close_batch(frame._capture_close_write_batch())
    else:
        frame._persist_chat_history_to_store()
    with sqlite3.connect(store.db_path) as db:
        facts = db.execute("SELECT json_extract(envelope_json,'$.body.operation_id') "
                           "FROM durable_facts WHERE kind='failed'").fetchall()
    assert sorted(json.loads(row[0].removeprefix("web:")) for row in facts) == [[1, "one", "send"], [1, "two", "send"]]


@pytest.mark.parametrize("race", [False, True])
def test_clean_pending_web_final_keeps_its_canonical_target(frame, store, monkeypatch, race):
    store.set_meta(V2_MIGRATION_KEY, "enable-v2")
    message(store)
    turn, = store.load_turns("web")
    store.replace_turns_from("web", [dict(turn, request_status="done", answer_md="original")])
    setup_active(frame, store)
    frame._close_pair_id = frame._close_publication_pair = "pair"
    frame._chat_turn_dirty_from.clear()
    frame._queue_remote_final("web", 0)
    batch = frame._capture_close_write_batch()
    if race:
        load = store.load_pending_history_final
        def interleave(*args):
            snapshot = load(*args)
            revision = store.begin_clear_operation("web", idempotency_key="clear")["revision"]
            message(store, revision=revision)
            replacement, = store.load_turns("web")
            store.replace_turns_from("web", [dict(replacement, request_status="done", answer_md="replacement")])
            return snapshot
        monkeypatch.setattr(store, "load_pending_history_final", interleave)
    frame._write_close_batch(batch)
    with sqlite3.connect(store.db_path) as db:
        finals = db.execute("SELECT json_extract(envelope_json,'$.body.text') "
                            "FROM durable_facts WHERE kind='assistant_final'").fetchall()
        projections = db.execute("SELECT 1 FROM durable_facts WHERE kind='execution_entry'").fetchall()
    assert finals == ([] if race else [("original",)])
    assert bool(projections) != race


@pytest.mark.parametrize("archived", [False, True])
def test_replay_refreshes_committed_answer_and_summary_timestamp(frame, store, archived):
    setup_active(frame, store)
    owner = "archive" if archived else "web"
    if archived:
        store.upsert_chat({"id": owner, "model": CHATGPT_WEB_MODEL_ID})
        frame.archived_chats = [store.load_chat(owner)]
    req = payload(chat_id=owner)
    frame.input_edit.SetValue("keep draft")
    status, receipt = frame._remote_api_message(req)
    assert status == 200
    frame._remote_api_state_ui({"chat_id": owner})
    turn, = store.load_turns(owner)
    store.replace_turns_from(owner, [dict(turn, request_status="done", answer_md="worker final")])
    summary = store.load_chat_summary(owner)
    summary["updated_at"] += 100
    store.upsert_chat(summary)
    assert frame._remote_api_message(req) == (200, receipt)
    state = frame._remote_api_state_ui({"chat_id": owner})[1]
    assert state["turns"][0]["answer"] == "worker final"
    assert state["updated_at"] == summary["updated_at"]
    row, = [row for row in frame._remote_api_history_list_ui()[1]["chats"] if row["chat_id"] == owner]
    assert row["updated_at"] == summary["updated_at"]
    assert frame.input_edit.GetValue() == "keep draft"
    assert frame.active_chat_id == "web"
