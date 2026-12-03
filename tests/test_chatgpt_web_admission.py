import sqlite3
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from types import SimpleNamespace

import pytest

from chat_store import CHATGPT_WEB_MODEL_ID, ChatStore
from mc_frame_remote_routes import RemoteRoutesMixin


@pytest.fixture
def store(tmp_path):
    result = ChatStore(tmp_path / "admission.db")
    result.initialize()
    result.upsert_chat({"id": "web", "model": CHATGPT_WEB_MODEL_ID})
    return result


def message(store, **changes):
    # The dedicated route only needs storage and the pending-clear guard.
    frame = SimpleNamespace(chat_store=store, _chat_store_enabled=True, _clear_pending_for=lambda owner: False)
    payload = {"chat_id": "web", "device_id": "phone", "client_send_id": "send",
               "revision": 1, "model": CHATGPT_WEB_MODEL_ID, "text": "  hello\n",
               "tool_settings": {"model": "thinking", "effort": "high"}}
    return RemoteRoutesMixin._remote_api_message_ui(frame, {**payload, **changes})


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
    assert receipt["turn_index"] == 0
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
    assert message(store, device_id="another-phone")[1]["turn_index"] == 1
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
    store.replace_turns_from("web", [dict(done, provider_message_id="conflicting")], start_index=1)
    assert store.load_turns("web")[1]["provider_message_id"] == "original"
    assert message(store) == receipt
