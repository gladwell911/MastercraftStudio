import io
import sys
import threading
import time
import pytest

from codex_client import CodexAppServerClient, CodexEvent, _event_from_item
from codex_worker_process import CodexWorkerRuntime
from codex_worker_protocol import decode_worker_line, encode_worker_message, make_ui_request, validate_chat_scoped_message


class FakeCodexClient:
    def __init__(self, on_event=None, codex_model="codex/main"):
        self.on_event = on_event
        self.codex_model = codex_model
        self.started_threads = []
        self.started_turns = []
        self.steered_turns = []
        self.resumed_threads = []
        self.compacted_threads = []
        self.interrupted_turns = []
        self.replies = []
        self.operations = []
        self.closed = False

    def prepare_task(self, cwd):
        self.operations.append(("prepare", cwd))

    def start_thread(self, **kwargs):
        self.operations.append(("start_thread", kwargs.get("cwd")))
        self.started_threads.append(kwargs)
        return {"thread": {"id": "thread-1"}}

    def resume_thread(self, thread_id, **kwargs):
        self.operations.append(("resume_thread", thread_id))
        self.resumed_threads.append((thread_id, kwargs))
        return {"thread": {"id": thread_id}}

    def start_turn_items(self, thread_id, items, service_tier=None, **policy):
        self.operations.append(("start_turn", thread_id))
        self.started_turns.append((thread_id, items, service_tier))
        return {"turn": {"id": "turn-1"}}

    def steer_turn_items(self, thread_id, turn_id, items):
        self.operations.append(("steer", thread_id))
        self.steered_turns.append((thread_id, turn_id, items))
        return {"turn": {"id": "turn-steered"}}

    def respond_tool_request_user_input(self, request_id, answers):
        self.replies.append((request_id, answers))

    def respond_command_approval(self, request_id, decision):
        self.replies.append((request_id, decision))

    def compact_thread(self, thread_id):
        self.compacted_threads.append(thread_id)
        return {}

    def interrupt_turn(self, thread_id, turn_id):
        self.interrupted_turns.append((thread_id, turn_id))
        return {}

    def close(self):
        self.closed = True


def test_reused_start_completed_only_items_and_late_tool_keep_each_accepted_owner():
    output = io.StringIO()
    runtime = CodexWorkerRuntime(client_factory=lambda cb, model: FakeCodexClient(cb, model), output=output)
    for idx in (2, 3):
        runtime.handle_message(make_ui_request(str(idx), "start_turn", {"chat_id":"chat", "turn_idx":idx,
            "context_generation":37, "thread_id":"thread-1", "question":f"q{idx}"}))
        if idx == 2:
            runtime._clients[("chat","codex/main")].on_event(_event_from_item("item/started", {
                "threadId":"thread-1","turnId":"turn-1","item":{"id":"old-tool","type":"commandExecution","command":"fixture"}}))
    client = runtime._clients[("chat","codex/main")]
    completion = CodexEvent(type="turn_completed",thread_id="thread-1",turn_id="turn-1",status="completed",
        data={"items":[{"id":"accepted","type":"userMessage","content":[{"type":"text","text":"q3"}]},
            {"id":"final","type":"agentMessage","phase":"final_answer","text":"fresh final"}]})
    output.seek(0); output.truncate()
    client.on_event(completion)
    client.on_event(_event_from_item("item/completed", {"threadId":"thread-1","turnId":"turn-1",
        "item":{"id":"old-tool","type":"commandExecution","command":"fixture","status":"completed"}}))
    messages = [decode_worker_line(line+"\n")["payload"] for line in output.getvalue().splitlines()]
    assert [message["turn_idx"] for message in messages] == [3, 3, 3, 2]
    assert messages[2]["completion_owners"] == [{"turn_idx":idx,"context_generation":37} for idx in (2, 3)]
    assert "ownership_error" not in messages[2]["event"]["data"]


def test_failed_reused_start_preserves_unseen_old_final_without_registering_append():
    class Provider(FakeCodexClient):
        def start_turn_items(self, thread_id, items, service_tier=None, **policy):
            if self.started_turns:
                self.on_event(_event_from_item("item/completed", {"threadId":thread_id,"turnId":"turn-1",
                    "item":{"id":"prior-final","type":"agentMessage","phase":"final_answer","text":"prior final"}}))
                raise RuntimeError("append rejected")
            return super().start_turn_items(thread_id, items, service_tier)
    output = io.StringIO()
    runtime = CodexWorkerRuntime(client_factory=lambda cb, model: Provider(cb, model), output=output)
    for idx in (0, 1):
        runtime.handle_message(make_ui_request(str(idx),"start_turn", {"chat_id":"chat","turn_idx":idx,
            "context_generation":37,"thread_id":"thread-1","question":f"q{idx}"}))
    runtime._clients[("chat","codex/main")].on_event(CodexEvent(type="turn_completed",thread_id="thread-1",turn_id="turn-1",status="completed"))
    messages = [decode_worker_line(line+"\n") for line in output.getvalue().splitlines()]
    final = next(message["payload"] for message in messages if message["type"] == "event" and message["payload"]["event"].get("text") == "prior final")
    assert final["turn_idx"] == 0
    assert messages[-1]["payload"]["completion_owners"] == [{"turn_idx":0,"context_generation":37}]


@pytest.mark.parametrize("content", [None, "not a list", {"text":"q1"}])
def test_reused_ack_normalizes_nonlist_user_content_consistently(content):
    class Provider(FakeCodexClient):
        def start_turn_items(self, thread_id, items, service_tier=None, **policy):
            if self.started_turns:
                self.on_event(CodexEvent(type="item_completed",subtype="userMessage",item_id="accepted",
                    thread_id=thread_id,turn_id="turn-1",text="q1",data={"content":content}))
            return super().start_turn_items(thread_id, items, service_tier)
    output = io.StringIO()
    runtime = CodexWorkerRuntime(client_factory=lambda cb, model: Provider(cb, model), output=output)
    for idx in (0,1):
        runtime.handle_message(make_ui_request(str(idx), "start_turn", {"chat_id":"chat", "turn_idx":idx,
            "context_generation":37,"thread_id":"thread-1","question":f"q{idx}"}))
    messages = [decode_worker_line(line+"\n") for line in output.getvalue().splitlines()]
    assert not any(message["type"] == "error" for message in messages)
    assert messages[-1]["payload"]["turn_idx"] == 1


def test_tool_capacity_does_not_consume_reserved_final_ownership():
    output = io.StringIO()
    runtime = CodexWorkerRuntime(client_factory=lambda cb, model: FakeCodexClient(cb, model), output=output)
    runtime.MAX_EVENT_SCOPES = 2
    runtime.handle_message(make_ui_request("first","start_turn", {"chat_id":"chat","turn_idx":0,"question":"q"}))
    client = runtime._clients[("chat","codex/main")]
    for idx in range(9):
        client.on_event(_event_from_item("item/completed", {"threadId":"thread-1","turnId":"turn-1",
            "item":{"id":f"tool-{idx}","type":"commandExecution","command":"fixture"}}))
    client.on_event(_event_from_item("item/completed", {"threadId":"thread-1","turnId":"turn-1",
        "item":{"id":"final","type":"agentMessage","phase":"final_answer","text":"reserved final"}}))
    messages = [decode_worker_line(line+"\n") for line in output.getvalue().splitlines()]
    assert any(message["type"] == "diagnostic" for message in messages)
    assert not any(message["type"] == "error" for message in messages)
    assert messages[-1]["payload"]["turn_idx"] == 0
    assert messages[-1]["payload"]["event"]["text"] == "reserved final"


@pytest.mark.parametrize("conflict", ["owner_limit", "thread"])
def test_rejected_ack_keeps_original_command_and_thread_routing(conflict):
    output = io.StringIO()
    runtime = CodexWorkerRuntime(client_factory=lambda cb, model: FakeCodexClient(cb, model), output=output)
    if conflict == "owner_limit": runtime.MAX_EVENT_SCOPES = 1
    runtime.handle_message(make_ui_request("first","start_turn", {"chat_id":"chat","turn_idx":0,"question":"q0"}))
    before_command = dict(runtime._active_command_owners)
    before_thread = dict(runtime._thread_turn_scopes)
    runtime.handle_message(make_ui_request("second","start_turn", {"chat_id":"chat","turn_idx":1,
        "thread_id":"other-thread" if conflict == "thread" else "thread-1","question":"q1"}))
    assert runtime._active_command_owners == before_command
    assert runtime._thread_turn_scopes == before_thread
    runtime._clients[("chat","codex/main")].on_event(CodexEvent(type="token_count",thread_id="thread-1"))
    messages = [decode_worker_line(line+"\n") for line in output.getvalue().splitlines()]
    assert any(message["type"] == "error" for message in messages)
    assert messages[-1]["payload"]["turn_idx"] == 0


@pytest.mark.parametrize("failure", ["exception", "overflow"])
def test_prior_preservation_overflow_isolates_unknown_and_keeps_known_terminal(failure):
    class Provider(FakeCodexClient):
        def start_turn_items(self, thread_id, items, service_tier=None, **policy):
            if self.started_turns:
                self.on_event(CodexEvent(type="item_completed",thread_id=thread_id,turn_id="turn-1",item_id="unknown",
                    subtype="agentMessage",phase="final_answer",text="ambiguous" * 300))
                pending = runtime._startup_events[("chat","codex/main")]
                assert pending["prior_bytes"] <= runtime.MAX_STARTUP_EVENT_BYTES
                assert pending["prior_overflow"]
                self.on_event(CodexEvent(type="item_completed",thread_id=thread_id,turn_id="turn-1",item_id="known-final",
                    subtype="agentMessage",phase="final_answer",text="known prior final"))
                self.on_event(CodexEvent(type="turn_completed",thread_id=thread_id,turn_id="turn-1",status="completed"))
                if failure == "exception": raise RuntimeError("append rejected")
            return super().start_turn_items(thread_id, items, service_tier)
    output = io.StringIO()
    runtime = CodexWorkerRuntime(client_factory=lambda cb, model: Provider(cb, model), output=output)
    runtime.handle_message(make_ui_request("first","start_turn", {"chat_id":"chat","turn_idx":0,"question":"q0"}))
    runtime._clients[("chat","codex/main")].on_event(CodexEvent(type="item_started",thread_id="thread-1",turn_id="turn-1",
        item_id="known-final",subtype="agentMessage"))
    runtime.MAX_STARTUP_EVENT_BYTES = 400
    runtime.handle_message(make_ui_request("second","start_turn", {"chat_id":"chat","turn_idx":1,"thread_id":"thread-1","question":"q1"}))
    messages = [decode_worker_line(line+"\n") for line in output.getvalue().splitlines()]
    assert any(message["type"] == "diagnostic" and message["payload"]["reason"] == "buffer_overflow" for message in messages)
    finals = [message["payload"] for message in messages if message["type"] == "event" and message["payload"]["event"]["text"]]
    assert len(finals) == 1 and finals[0]["turn_idx"] == 0 and finals[0]["event"]["text"] == "known prior final"
    completion = next(message["payload"] for message in messages if message["type"] == "event" and message["payload"]["event"]["type"] == "turn_completed")
    assert completion["completion_owners"] == [{"turn_idx":0,"context_generation":0}]
    assert "overflow" in completion["event"]["data"]["ownership_error"]


class RaisingTurnCodexClient(FakeCodexClient):
    def start_turn_items(self, thread_id, items, service_tier=None, **policy):
        raise RuntimeError("turn failed")


def test_each_new_task_prepares_before_thread_start_or_resume_and_turn():
    client = FakeCodexClient()
    runtime = CodexWorkerRuntime(client_factory=lambda *_: client, output=io.StringIO())
    for index, thread_id in enumerate(("", "thread-1", "thread-1")):
        runtime.handle_message(make_ui_request(str(index), "start_turn", {
            "chat_id": "chat", "turn_idx": index, "question": "next", "cwd": "C:/workspace",
            "thread_id": thread_id,
        }))
    assert client.operations == [
        ("prepare", "C:/workspace"), ("start_thread", "C:/workspace"), ("start_turn", "thread-1"),
        ("prepare", "C:/workspace"), ("resume_thread", "thread-1"), ("start_turn", "thread-1"),
        ("prepare", "C:/workspace"), ("resume_thread", "thread-1"), ("start_turn", "thread-1"),
    ]


def test_failed_task_preparation_does_not_resume_or_start_turn():
    class FailedPreparationClient(FakeCodexClient):
        def prepare_task(self, cwd):
            raise RuntimeError("skills refresh failed")
    client = FailedPreparationClient()
    output = io.StringIO()
    runtime = CodexWorkerRuntime(client_factory=lambda *_: client, output=output)
    runtime.handle_message(make_ui_request("new", "start_turn", {
        "chat_id": "chat", "turn_idx": 0, "thread_id": "existing", "question": "next",
    }))
    assert client.resumed_threads == []
    assert client.started_turns == []
    messages = [decode_worker_line(line + "\n") for line in output.getvalue().splitlines()]
    assert [message["type"] for message in messages] == ["error"]
    assert "skills refresh failed" in messages[0]["payload"]["message"]


class EarlyUsageCodexClient(FakeCodexClient):
    def start_turn_items(self, thread_id, items, service_tier=None, **policy):
        self.on_event(CodexEvent(type="token_count", thread_id=thread_id, turn_id="turn-early"))
        return {"turn": {"id": "turn-early"}}


class UniqueTurnCodexClient(FakeCodexClient):
    def start_turn_items(self, thread_id, items, service_tier=None, **policy):
        self.started_turns.append((thread_id, items, service_tier))
        return {"turn": {"id": f"turn-{len(self.started_turns)}"}}


class InformationCodexClient(FakeCodexClient):
    def read_account(self, refresh_token=False):
        return {"account": {"type": "chatgpt", "id": "account-1"}}

    def read_rate_limits(self):
        return {"rateLimits": {"limitId": "codex", "secondary": {
            "windowDurationMins": 10080, "usedPercent": 25, "resetsAt": 1770000000,
        }}}


class RaisingReplyCodexClient(FakeCodexClient):
    def respond_tool_request_user_input(self, request_id, answers):
        raise RuntimeError("reply failed")


class MissingResumeCodexClient(FakeCodexClient):
    def __init__(self, on_event=None, codex_model="codex/main", message="thread not found"):
        super().__init__(on_event, codex_model)
        self.message = message

    def start_thread(self, **kwargs):
        self.started_threads.append(kwargs)
        return {"thread": {"id": "thread-recovered"}}

    def resume_thread(self, thread_id, **kwargs):
        self.resumed_threads.append((thread_id, kwargs))
        raise RuntimeError(self.message)


class NoActiveSteerCodexClient(FakeCodexClient):
    def steer_turn_items(self, thread_id, turn_id, items):
        self.operations.append(("steer", thread_id))
        self.steered_turns.append((thread_id, turn_id, items))
        raise RuntimeError("no active turn to steer")


class OverlapDetectingOutput:
    def __init__(self):
        self.lines = []
        self.overlapped = False
        self._active_writes = 0
        self._first_write_entered = threading.Event()
        self._guard = threading.Lock()

    def write(self, text):
        with self._guard:
            self._active_writes += 1
            if self._active_writes > 1:
                self.overlapped = True
            self._first_write_entered.set()
        time.sleep(0.02)
        self.lines.append(text)
        with self._guard:
            self._active_writes -= 1

    def flush(self):
        pass


def test_worker_runtime_start_turn_emits_active_thread_state_and_turn_started_ack():
    output = io.StringIO()
    created = []

    runtime = CodexWorkerRuntime(
        client_factory=lambda on_event, codex_model: created.append(FakeCodexClient(on_event, codex_model))
        or created[-1],
        output=output,
    )

    runtime.handle_message(
        make_ui_request(
            "req-1",
            "start_turn",
            {
                "chat_id": "chat-c",
                "turn_idx": 0,
                "question": "问题",
                "model": "codex/main",
                "cwd": "c:/code/sj",
                "thread_id": "",
                "turn_id": "",
                "input_items": [{"type": "text", "text": "问题"}],
                "attachments": [],
                "service_tier": "fast",
            },
        )
    )

    messages = [decode_worker_line(line + "\n") for line in output.getvalue().splitlines()]
    assert any(
        item["type"] == "thread_state"
        and item["payload"]["chat_id"] == "chat-c"
        and item["payload"]["active"] is True
        for item in messages
    )
    assert any(item["type"] == "turn_started_ack" and item["payload"]["turn_id"] == "turn-1" for item in messages)
    assert not any(item["type"] == "turn_finished" for item in messages)
    assert created[0].started_threads[0]["cwd"] == "c:/code/sj"
    assert created[0].started_threads[0]["approval_policy"] == "on-request"
    assert created[0].started_threads[0]["sandbox"] == "danger-full-access"
    assert created[0].started_threads[0]["personality"] == "pragmatic"
    assert created[0].started_turns[0][2] == "fast"


def test_worker_completion_releases_private_process_when_unsubscribe_is_unsupported(tmp_path, monkeypatch):
    script = tmp_path / "old_app_server.py"
    ready = tmp_path / "finish"
    unsubscribed = tmp_path / "unsubscribed"
    script.write_text("""
import json
from pathlib import Path
import sys
import time

finish, unsubscribed = map(Path, sys.argv[1:3])
for line in sys.stdin:
    request = json.loads(line)
    method = request["method"]
    if "id" not in request:
        continue
    response = {"id": request["id"]}
    if method in {"thread/read", "thread/resume"}:
        response["result"] = {"thread": {"id": "thread-old", "cwd": str(finish.parent)}}
    elif method == "turn/start":
        response["result"] = {"turn": {"id": "turn-old"}}
    elif method == "thread/unsubscribe":
        unsubscribed.write_text(request["params"]["threadId"], encoding="utf-8")
        response["error"] = {"code": -32601, "message": "Method not found"}
    else:
        response["result"] = {}
    print(json.dumps(response), flush=True)
    if method == "turn/start":
        deadline = time.monotonic() + 10
        while not finish.exists() and time.monotonic() < deadline:
            time.sleep(.01)
        print(json.dumps({"method": "turn/completed", "params": {
            "threadId": "thread-old", "turn": {"id": "turn-old", "status": "completed"},
        }}), flush=True)
""", encoding="utf-8")
    monkeypatch.setattr(CodexAppServerClient, "_app_server_command",
                        lambda _: [sys.executable, "-u", str(script), str(ready), str(unsubscribed)])

    completed = threading.Event()

    class WorkerOutput(io.StringIO):
        def write(self, line):
            result = super().write(line)
            message = decode_worker_line(line)
            if message["type"] == "event" and message["payload"]["event"]["type"] == "turn_completed":
                completed.set()
            return result

    output = WorkerOutput()
    runtime = CodexWorkerRuntime(output=output)
    chat_id, model = "original-chat", "codex/main"
    try:
        runtime.handle_message(make_ui_request("request", "start_turn", {
            "chat_id": chat_id, "turn_idx": 0, "context_generation": 9, "model": model,
            "cwd": str(tmp_path), "native_home": str(tmp_path), "native_user_home": True, "thread_id": "thread-old",
            "input_items": [{"type": "text", "text": "hello"}],
        }))
        client = runtime._clients[(chat_id, model)]
        process = client._proc
        assert process is not None and process.poll() is None, output.getvalue()
        ready.touch()
        assert completed.wait(10), output.getvalue()
        assert unsubscribed.read_text(encoding="utf-8") == "thread-old"
        assert process.poll() is not None and client._proc is None
        messages = [decode_worker_line(line + "\n") for line in output.getvalue().splitlines()]
        turn, = [message["payload"] for message in messages
                 if message["type"] == "event" and message["payload"]["event"]["type"] == "turn_completed"]
        assert turn["chat_id"] == chat_id and turn["turn_idx"] == 0
        assert turn["event"]["turn_id"] == "turn-old" and turn["context_generation"] == 9
    finally:
        runtime.close()


def test_worker_events_keep_thread_scope_when_new_turn_or_model_starts():
    class ScopedClient(FakeCodexClient):
        def start_turn_items(self, thread_id, items, service_tier=None, **policy):
            super().start_turn_items(thread_id, items, service_tier)
            return {"turn": {"id": f"turn-{thread_id}"}}
    output = io.StringIO()
    created = []
    runtime = CodexWorkerRuntime(
        client_factory=lambda on_event, codex_model: created.append(ScopedClient(on_event, codex_model))
        or created[-1],
        output=output,
    )
    starts = [
        ("codex/main", "thread-old", 0, 0),
        ("codex/main", "thread-new", 1, 1),
        ("codex/other", "thread-new", 2, 2),
    ]
    for model, thread_id, turn_idx, generation in starts:
        runtime.handle_message(make_ui_request(
            f"req-{turn_idx}", "start_turn",
            {"chat_id": "chat-c", "model": model, "thread_id": thread_id,
             "turn_idx": turn_idx, "context_generation": generation,
             "input_items": [{"type": "text", "text": "q"}]},
        ))

    created[0].on_event(CodexEvent(type="token_count", thread_id="thread-old"))
    created[0].on_event(CodexEvent(type="token_count", thread_id="thread-new"))
    created[1].on_event(CodexEvent(type="token_count", thread_id="thread-new"))
    created[0].on_event(CodexEvent(type="token_count", thread_id="thread-unknown"))
    events = [decode_worker_line(line + "\n")["payload"] for line in output.getvalue().splitlines()
              if decode_worker_line(line + "\n")["type"] == "event"]
    assert [(event.get("turn_idx"), event.get("context_generation")) for event in events] == [
        (0, 0), (1, 1), (2, 2), (None, None),
    ]


def test_worker_early_token_event_preserves_scope_after_owner_ack():
    output = io.StringIO()
    runtime = CodexWorkerRuntime(client_factory=lambda callback, model: EarlyUsageCodexClient(callback, model), output=output)
    runtime.handle_message(make_ui_request(
        "req-early", "start_turn",
        {"chat_id": "chat-c", "model": "codex/main", "turn_idx": 4,
         "context_generation": 7, "input_items": [{"type": "text", "text": "q"}]},
    ))
    messages = [decode_worker_line(line + "\n") for line in output.getvalue().splitlines()]
    assert [item["type"] for item in messages[:3]] == ["thread_state", "turn_started_ack", "event"]
    assert messages[2]["payload"]["turn_idx"] == 4
    assert messages[2]["payload"]["context_generation"] == 7
    assert messages[1]["payload"]["context_generation"] == 7


def test_worker_old_turn_on_same_thread_keeps_its_original_scope():
    output = io.StringIO()
    created = []
    runtime = CodexWorkerRuntime(
        client_factory=lambda callback, model: created.append(UniqueTurnCodexClient(callback, model)) or created[-1],
        output=output,
    )
    for idx, generation in [(0, 4), (1, 5)]:
        runtime.handle_message(make_ui_request(
            f"req-{idx}", "start_turn",
            {"chat_id": "chat-c", "model": "codex/main", "thread_id": "thread-1",
             "turn_idx": idx, "context_generation": generation,
             "input_items": [{"type": "text", "text": "q"}]},
        ))
    created[0].on_event(CodexEvent(type="token_count", thread_id="thread-1", turn_id="turn-1"))
    created[0].on_event(CodexEvent(type="token_count", thread_id="thread-1", turn_id="turn-2"))
    events = [decode_worker_line(line + "\n")["payload"] for line in output.getvalue().splitlines()
              if decode_worker_line(line + "\n")["type"] == "event"]
    assert [(event.get("turn_idx"), event.get("context_generation")) for event in events] == [(0, 4), (1, 5)]


def test_worker_event_scopes_are_bounded_and_evicted_events_are_unscoped():
    output = io.StringIO()
    created = []
    runtime = CodexWorkerRuntime(
        client_factory=lambda callback, model: created.append(UniqueTurnCodexClient(callback, model)) or created[-1],
        output=output,
    )
    for idx in range(runtime.MAX_EVENT_SCOPES + 1):
        runtime.handle_message(make_ui_request(
            f"req-{idx}", "start_turn",
            {"chat_id": "chat-c", "model": "codex/main", "thread_id": f"thread-{idx}",
             "turn_idx": idx, "context_generation": idx,
             "input_items": [{"type": "text", "text": "q"}]},
        ))
    assert len(runtime._thread_turn_scopes) == runtime.MAX_EVENT_SCOPES
    assert len(runtime._turn_id_scopes) == runtime.MAX_EVENT_SCOPES
    created[0].on_event(CodexEvent(type="token_count", thread_id="thread-0", turn_id="turn-1"))
    created[0].on_event(CodexEvent(type="token_count", thread_id=f"thread-{runtime.MAX_EVENT_SCOPES}",
                                   turn_id=f"turn-{runtime.MAX_EVENT_SCOPES + 1}"))
    events = [decode_worker_line(line + "\n")["payload"] for line in output.getvalue().splitlines()
              if decode_worker_line(line + "\n")["type"] == "event"]
    assert [(event.get("turn_idx"), event.get("context_generation")) for event in events] == [
        (None, None), (runtime.MAX_EVENT_SCOPES, runtime.MAX_EVENT_SCOPES),
    ]


def test_worker_reads_chat_information_with_request_identity():
    output = io.StringIO()
    runtime = CodexWorkerRuntime(client_factory=lambda callback, model: InformationCodexClient(callback, model), output=output)
    runtime.handle_message(make_ui_request(
        "req-info", "read_chat_information", {"chat_id": "chat-1", "model": "codex/main",
                                               "identity": ["chat-1", "codex/main", "thread-1", "account-1"],
                                               "generation": 3},
    ))
    message = decode_worker_line(output.getvalue())
    assert message["type"] == "chat_information"
    assert message["id"] == "req-info"
    assert message["payload"]["identity"] == ["chat-1", "codex/main", "thread-1", "account-1"]
    assert message["payload"]["generation"] == 3
    assert message["payload"]["account"]["account"]["id"] == "account-1"
    assert message["payload"]["rate_limits"]["rateLimits"]["secondary"]["usedPercent"] == 25


def test_worker_runtime_reply_user_input_routes_to_matching_chat_client():
    output = io.StringIO()
    created = []
    runtime = CodexWorkerRuntime(
        client_factory=lambda on_event, codex_model: created.append(FakeCodexClient(on_event, codex_model))
        or created[-1],
        output=output,
    )
    runtime.handle_message(
        make_ui_request(
            "req-1",
            "start_turn",
            {
                "chat_id": "chat-c",
                "turn_idx": 0,
                "question": "问题",
                "model": "codex/main",
                "cwd": "c:/code/sj",
                "thread_id": "",
                "turn_id": "",
                "input_items": [{"type": "text", "text": "问题"}],
                "attachments": [],
                "service_tier": "",
            },
        )
    )

    runtime.handle_message(
        make_ui_request(
            "req-2",
            "reply_user_input",
            {"chat_id": "chat-c", "request_id": "ask-1", "answers": {"reply": ["ok"]}},
        )
    )

    assert created[0].replies == [("ask-1", {"reply": ["ok"]})]


def test_worker_runtime_reply_user_input_failure_emits_scoped_error_not_fatal():
    output = io.StringIO()
    created = []
    runtime = CodexWorkerRuntime(
        client_factory=lambda on_event, codex_model: created.append(RaisingReplyCodexClient(on_event, codex_model))
        or created[-1],
        output=output,
    )
    runtime.handle_message(
        make_ui_request(
            "req-start",
            "start_turn",
            {
                "chat_id": "chat-c",
                "turn_idx": 4,
                "question": "闂",
                "model": "model-a",
                "cwd": "c:/code/sj",
                "thread_id": "",
                "turn_id": "",
                "input_items": [{"type": "text", "text": "闂"}],
                "attachments": [],
                "service_tier": "",
            },
        )
    )

    runtime.handle_message(
        make_ui_request(
            "req-reply",
            "reply_user_input",
            {"chat_id": "chat-c", "request_id": "ask-1", "answers": {"reply": ["ok"]}},
        )
    )

    messages = [decode_worker_line(line + "\n") for line in output.getvalue().splitlines()]
    scoped_errors = [
        item
        for item in messages
        if item["type"] == "error"
        and item.get("id") == "req-reply"
        and item["payload"]["chat_id"] == "chat-c"
        and item["payload"]["turn_idx"] == 4
        and item["payload"]["model"] == "model-a"
        and "reply failed" in item["payload"]["message"]
    ]
    assert scoped_errors
    assert not any(item["type"] == "fatal" for item in messages)


def test_worker_runtime_reply_user_input_uses_request_id_mapping_before_latest_chat_model():
    output = io.StringIO()
    created = []
    runtime = CodexWorkerRuntime(
        client_factory=lambda on_event, codex_model: created.append(FakeCodexClient(on_event, codex_model))
        or created[-1],
        output=output,
    )

    for idx, model in enumerate(("model-a", "model-b")):
        runtime.handle_message(
            make_ui_request(
                f"req-start-{idx}",
                "start_turn",
                {
                    "chat_id": "chat-c",
                    "turn_idx": idx,
                    "question": "问题",
                    "model": model,
                    "cwd": "c:/code/sj",
                    "thread_id": "",
                    "turn_id": "",
                    "input_items": [{"type": "text", "text": "问题"}],
                    "attachments": [],
                    "service_tier": "",
                },
            )
        )

    created[0].on_event(CodexEvent(type="server_request", request_id="ask-a", method="item/tool/requestUserInput"))

    runtime.handle_message(
        make_ui_request(
            "req-reply",
            "reply_user_input",
            {"chat_id": "chat-c", "request_id": "ask-a", "answers": {"reply": ["ok"]}},
        )
    )

    assert created[0].codex_model == "model-a"
    assert created[1].codex_model == "model-b"
    assert created[0].replies == [("ask-a", {"reply": ["ok"]})]
    assert created[1].replies == []


def test_worker_runtime_reply_user_input_with_unknown_request_id_errors_when_chat_has_multiple_clients():
    output = io.StringIO()
    created = []
    runtime = CodexWorkerRuntime(
        client_factory=lambda on_event, codex_model: created.append(FakeCodexClient(on_event, codex_model))
        or created[-1],
        output=output,
    )

    for idx, model in enumerate(("model-a", "model-b")):
        runtime.handle_message(
            make_ui_request(
                f"req-start-{idx}",
                "start_turn",
                {
                    "chat_id": "chat-c",
                    "turn_idx": idx,
                    "question": "问题",
                    "model": model,
                    "cwd": "c:/code/sj",
                    "thread_id": "",
                    "turn_id": "",
                    "input_items": [{"type": "text", "text": "问题"}],
                    "attachments": [],
                    "service_tier": "",
                },
            )
        )

    runtime.handle_message(
        make_ui_request(
            "req-reply",
            "reply_user_input",
            {"chat_id": "chat-c", "request_id": "unknown", "answers": {"reply": ["ok"]}},
        )
    )

    messages = [decode_worker_line(line + "\n") for line in output.getvalue().splitlines()]
    assert created[0].replies == []
    assert created[1].replies == []
    assert any(item["type"] == "error" and item.get("id") == "req-reply" for item in messages)


def test_worker_runtime_pending_input_mapping_is_scoped_by_chat_id():
    output = io.StringIO()
    created = []
    runtime = CodexWorkerRuntime(
        client_factory=lambda on_event, codex_model: created.append(FakeCodexClient(on_event, codex_model))
        or created[-1],
        output=output,
    )

    for chat_id, model in (("chat-a", "model-a"), ("chat-b", "model-b")):
        runtime.handle_message(
            make_ui_request(
                f"req-start-{chat_id}",
                "start_turn",
                {
                    "chat_id": chat_id,
                    "turn_idx": 0,
                    "question": "问题",
                    "model": model,
                    "cwd": "c:/code/sj",
                    "thread_id": "",
                    "turn_id": "",
                    "input_items": [{"type": "text", "text": "问题"}],
                    "attachments": [],
                    "service_tier": "",
                },
            )
        )

    created[0].on_event(CodexEvent(type="server_request", request_id="same-id", method="item/tool/requestUserInput"))
    created[1].on_event(CodexEvent(type="server_request", request_id="same-id", method="item/tool/requestUserInput"))

    runtime.handle_message(
        make_ui_request(
            "req-reply-a",
            "reply_user_input",
            {"chat_id": "chat-a", "request_id": "same-id", "answers": {"reply": ["a"]}},
        )
    )
    runtime.handle_message(
        make_ui_request(
            "req-reply-b",
            "reply_user_input",
            {"chat_id": "chat-b", "request_id": "same-id", "answers": {"reply": ["b"]}},
        )
    )

    assert created[0].replies == [("same-id", {"reply": ["a"]})]
    assert created[1].replies == [("same-id", {"reply": ["b"]})]


def test_worker_runtime_reply_user_input_without_chat_id_errors_even_when_request_id_is_known():
    output = io.StringIO()
    created = []
    runtime = CodexWorkerRuntime(
        client_factory=lambda on_event, codex_model: created.append(FakeCodexClient(on_event, codex_model))
        or created[-1],
        output=output,
    )
    runtime.handle_message(
        make_ui_request(
            "req-start",
            "start_turn",
            {
                "chat_id": "chat-a",
                "turn_idx": 0,
                "question": "问题",
                "model": "model-a",
                "cwd": "c:/code/sj",
                "thread_id": "",
                "turn_id": "",
                "input_items": [{"type": "text", "text": "问题"}],
                "attachments": [],
                "service_tier": "",
            },
        )
    )
    created[0].on_event(CodexEvent(type="server_request", request_id="ask-a", method="item/tool/requestUserInput"))

    runtime.handle_message(
        make_ui_request(
            "req-reply",
            "reply_user_input",
            {"request_id": "ask-a", "answers": {"reply": ["ok"]}},
        )
    )

    messages = [decode_worker_line(line + "\n") for line in output.getvalue().splitlines()]
    assert created[0].replies == []
    protocol_errors = [item for item in messages if item["type"] == "protocol_error" and item.get("id") == "req-reply"]
    assert protocol_errors
    validate_chat_scoped_message(protocol_errors[0])


def test_worker_runtime_pending_input_mapping_marks_same_chat_request_id_collision_ambiguous():
    output = io.StringIO()
    created = []
    runtime = CodexWorkerRuntime(
        client_factory=lambda on_event, codex_model: created.append(FakeCodexClient(on_event, codex_model))
        or created[-1],
        output=output,
    )

    for idx, model in enumerate(("model-a", "model-b")):
        runtime.handle_message(
            make_ui_request(
                f"req-start-{idx}",
                "start_turn",
                {
                    "chat_id": "chat-c",
                    "turn_idx": idx,
                    "question": "问题",
                    "model": model,
                    "cwd": "c:/code/sj",
                    "thread_id": "",
                    "turn_id": "",
                    "input_items": [{"type": "text", "text": "问题"}],
                    "attachments": [],
                    "service_tier": "",
                },
            )
        )

    created[0].on_event(CodexEvent(type="server_request", request_id="same-id", method="item/tool/requestUserInput"))
    created[1].on_event(CodexEvent(type="server_request", request_id="same-id", method="item/tool/requestUserInput"))

    runtime.handle_message(
        make_ui_request(
            "req-reply",
            "reply_user_input",
            {"chat_id": "chat-c", "request_id": "same-id", "answers": {"reply": ["ok"]}},
        )
    )

    messages = [decode_worker_line(line + "\n") for line in output.getvalue().splitlines()]
    assert created[0].replies == []
    assert created[1].replies == []
    assert any(item["type"] == "error" and item.get("id") == "req-reply" for item in messages)


def test_worker_runtime_start_turn_with_empty_chat_id_emits_error_without_creating_client():
    output = io.StringIO()
    created = []
    runtime = CodexWorkerRuntime(
        client_factory=lambda on_event, codex_model: created.append(FakeCodexClient(on_event, codex_model))
        or created[-1],
        output=output,
    )

    runtime.handle_message(
        make_ui_request(
            "req-empty-chat",
            "start_turn",
            {
                "chat_id": "",
                "turn_idx": 3,
                "question": "问题",
                "model": "model-a",
                "cwd": "c:/code/sj",
                "thread_id": "",
                "turn_id": "",
                "input_items": [{"type": "text", "text": "问题"}],
                "attachments": [],
                "service_tier": "",
            },
        )
    )

    messages = [decode_worker_line(line + "\n") for line in output.getvalue().splitlines()]
    assert created == []
    protocol_errors = [
        item for item in messages if item["type"] == "protocol_error" and item.get("id") == "req-empty-chat"
    ]
    assert protocol_errors
    validate_chat_scoped_message(protocol_errors[0])


def test_worker_runtime_start_turn_failure_emits_scoped_error():
    output = io.StringIO()
    created = []
    runtime = CodexWorkerRuntime(
        client_factory=lambda on_event, codex_model: created.append(RaisingTurnCodexClient(on_event, codex_model))
        or created[-1],
        output=output,
    )

    runtime.handle_message(
        make_ui_request(
            "req-fail",
            "start_turn",
            {
                "chat_id": "chat-c",
                "turn_idx": 7,
                "question": "问题",
                "model": "model-a",
                "cwd": "c:/code/sj",
                "thread_id": "",
                "turn_id": "",
                "input_items": [{"type": "text", "text": "问题"}],
                "attachments": [],
                "service_tier": "",
            },
        )
    )

    messages = [decode_worker_line(line + "\n") for line in output.getvalue().splitlines()]
    scoped_errors = [
        item
        for item in messages
        if item["type"] == "error"
        and item.get("id") == "req-fail"
        and item["payload"]["chat_id"] == "chat-c"
        and item["payload"]["turn_idx"] == 7
        and item["payload"]["model"] == "model-a"
    ]
    assert scoped_errors
    validate_chat_scoped_message(scoped_errors[0])
    assert any(
        item["type"] == "error"
        and item.get("id") == "req-fail"
        and item["payload"]["chat_id"] == "chat-c"
        and item["payload"]["turn_idx"] == 7
        and item["payload"]["model"] == "model-a"
        for item in messages
    )
    assert not any(item["type"] == "thread_state" and item["payload"].get("active") is True for item in messages)


def test_worker_runtime_start_turn_resumes_existing_thread_before_turn_items():
    output = io.StringIO()
    created = []
    runtime = CodexWorkerRuntime(
        client_factory=lambda on_event, codex_model: created.append(FakeCodexClient(on_event, codex_model))
        or created[-1],
        output=output,
    )

    runtime.handle_message(
        make_ui_request(
            "req-resume",
            "start_turn",
            {
                "chat_id": "chat-c",
                "turn_idx": 0,
                "question": "问题",
                "model": "model-a",
                "cwd": "c:/code/sj",
                "thread_id": "thread-existing",
                "turn_id": "",
                "input_items": [{"type": "text", "text": "问题"}],
                "attachments": [],
                "service_tier": "fast",
            },
        )
    )

    assert created[0].started_threads == []
    assert created[0].resumed_threads == [
        (
            "thread-existing",
            {
                "approval_policy": "on-request",
                "approvals_reviewer": "auto_review",
                "sandbox": "danger-full-access",
                "personality": "pragmatic",
                "cwd": "c:/code/sj",
                "service_tier": "fast",
            },
        )
    ]
    assert created[0].started_turns[0][0] == "thread-existing"


def test_worker_runtime_resume_thread_not_found_starts_new_thread_and_emits_state():
    output = io.StringIO()
    created = []
    runtime = CodexWorkerRuntime(
        client_factory=lambda on_event, codex_model: created.append(
            MissingResumeCodexClient(on_event, codex_model, "thread not found: thread-stale")
        )
        or created[-1],
        output=output,
    )

    runtime.handle_message(
        make_ui_request(
            "req-recover",
            "start_turn",
            {
                "chat_id": "chat-c",
                "turn_idx": 2,
                "question": "第三轮问题",
                "model": "model-a",
                "cwd": "c:/code/sj",
                "thread_id": "thread-stale",
                "turn_id": "turn-stale",
                "should_steer": True,
                "input_items": [{"type": "text", "text": "第三轮问题"}],
                "attachments": [],
                "service_tier": "",
                "history_turns": [{"question": "第一轮问题", "answer_md": "第一轮回答"}],
            },
        )
    )

    messages = [decode_worker_line(line + "\n") for line in output.getvalue().splitlines()]
    assert created[0].resumed_threads[0][0] == "thread-stale"
    assert created[0].started_threads
    assert created[0].started_turns[0][0] == "thread-recovered"
    assert "第一轮问题" in created[0].started_turns[0][1][0]["text"]
    assert "第三轮问题" in created[0].started_turns[0][1][0]["text"]
    assert any(
        item["type"] == "thread_state"
        and item["payload"]["thread_id"] == "thread-recovered"
        and item["payload"]["active"] is True
        for item in messages
    )


def test_worker_runtime_resume_no_rollout_found_starts_new_thread():
    output = io.StringIO()
    created = []
    runtime = CodexWorkerRuntime(
        client_factory=lambda on_event, codex_model: created.append(
            MissingResumeCodexClient(on_event, codex_model, "no rollout found for thread id thread-stale")
        )
        or created[-1],
        output=output,
    )

    runtime.handle_message(
        make_ui_request(
            "req-rollout",
            "start_turn",
            {
                "chat_id": "chat-c",
                "turn_idx": 1,
                "question": "继续",
                "model": "model-a",
                "cwd": "c:/code/sj",
                "thread_id": "thread-stale",
                "turn_id": "",
                "input_items": [{"type": "text", "text": "继续"}],
                "attachments": [],
                "service_tier": "fast",
                "history_turns": [],
            },
        )
    )

    messages = [decode_worker_line(line + "\n") for line in output.getvalue().splitlines()]
    assert created[0].started_threads[0]["service_tier"] == "fast"
    assert created[0].started_turns[0][0] == "thread-recovered"
    assert any(item["type"] == "thread_state" and item["payload"]["thread_id"] == "thread-recovered" for item in messages)


def test_worker_runtime_start_turn_steers_existing_active_turn():
    output = io.StringIO()
    created = []
    runtime = CodexWorkerRuntime(
        client_factory=lambda on_event, codex_model: created.append(FakeCodexClient(on_event, codex_model))
        or created[-1],
        output=output,
    )

    runtime.handle_message(
        make_ui_request(
            "req-steer",
            "start_turn",
            {
                "chat_id": "chat-c",
                "turn_idx": 0,
                "question": "继续",
                "model": "model-a",
                "cwd": "c:/code/sj",
                "thread_id": "thread-existing",
                "turn_id": "turn-active",
                "input_items": [{"type": "text", "text": "继续"}],
                "attachments": [],
                "service_tier": "",
                "should_steer": True,
                "history_turns": [],
            },
        )
    )

    assert created[0].steered_turns == [("thread-existing", "turn-active", [{"type": "text", "text": "继续"}])]
    assert created[0].started_turns == []
    assert created[0].resumed_threads[0][0] == "thread-existing"
    assert created[0].operations == [("prepare", "c:/code/sj"), ("resume_thread", "thread-existing"),
                                     ("steer", "thread-existing")]


def test_worker_runtime_live_turn_steers_without_resuming_again():
    client = FakeCodexClient()
    runtime = CodexWorkerRuntime(client_factory=lambda *_: client, output=io.StringIO())
    runtime.handle_message(make_ui_request("first", "start_turn", {
        "chat_id": "chat", "turn_idx": 0, "question": "first"}))
    client.operations.clear()

    runtime.handle_message(make_ui_request("followup", "start_turn", {
        "chat_id": "chat", "turn_idx": 1, "thread_id": "thread-1", "turn_id": "turn-1",
        "should_steer": True, "question": "followup"}))

    assert client.operations == [("steer", "thread-1")]
    assert client.steered_turns[-1][2] == [{"type": "text", "text": "followup"}]


def test_worker_runtime_stale_steer_thread_missing_recovers_once():
    class MissingSteerClient(FakeCodexClient):
        def start_thread(self, **kwargs):
            self.operations.append(("start_thread", kwargs.get("cwd")))
            return {"thread": {"id": "thread-recovered"}}

        def steer_turn_items(self, thread_id, turn_id, items):
            self.operations.append(("steer", thread_id))
            raise RuntimeError("turn/steer: thread not found")

    client = MissingSteerClient()
    output = io.StringIO()
    runtime = CodexWorkerRuntime(client_factory=lambda *_: client, output=output)
    runtime.handle_message(make_ui_request("stale", "start_turn", {
        "chat_id": "chat", "turn_idx": 1, "thread_id": "thread-stale", "turn_id": "turn-old",
        "should_steer": True, "question": "new question",
        "history_turns": [{"question": "old question", "answer_md": "old answer"}]}))

    assert client.operations == [("prepare", ""), ("resume_thread", "thread-stale"),
                                 ("steer", "thread-stale"), ("start_thread", ""),
                                 ("start_turn", "thread-recovered")]
    assert len(client.started_turns) == 1
    prompt = client.started_turns[0][1][0]["text"]
    assert prompt.count("new question") == 1
    assert "old answer" in prompt
    messages = [decode_worker_line(line + "\n") for line in output.getvalue().splitlines()]
    assert any(item["type"] == "turn_started_ack" and item["payload"]["thread_id"] == "thread-recovered"
               for item in messages)


@pytest.mark.parametrize("require_existing_turn", [False, True])
def test_worker_runtime_expired_steer_respects_expected_turn(require_existing_turn):
    output = io.StringIO()
    created = []
    runtime = CodexWorkerRuntime(
        client_factory=lambda on_event, codex_model: created.append(NoActiveSteerCodexClient(on_event, codex_model))
        or created[-1],
        output=output,
    )

    runtime.handle_message(
        make_ui_request(
            "req-steer-fallback",
            "start_turn",
            {
                "chat_id": "chat-c",
                "turn_idx": 0,
                "question": "继续",
                "model": "model-a",
                "cwd": "c:/code/sj",
                "thread_id": "thread-existing",
                "turn_id": "turn-active",
                "input_items": [{"type": "text", "text": "继续"}],
                "attachments": [],
                "service_tier": "fast",
                "should_steer": True,
                "require_existing_turn": require_existing_turn,
                "history_turns": [],
            },
        )
    )

    messages = [decode_worker_line(line + "\n") for line in output.getvalue().splitlines()]
    assert created[0].steered_turns == [("thread-existing", "turn-active", [{"type": "text", "text": "继续"}])]
    if require_existing_turn:
        assert not created[0].started_turns
        assert any(item["type"] == "error" for item in messages)
        assert not any(item["type"] == "turn_started_ack" for item in messages)
        return
    assert created[0].started_turns == [("thread-existing", [{"type": "text", "text": "继续"}], "fast")]
    assert created[0].operations == [("prepare", "c:/code/sj"), ("resume_thread", "thread-existing"),
                                      ("steer", "thread-existing"), ("start_turn", "thread-existing")]
    assert any(item["type"] == "turn_started_ack" for item in messages)


def test_worker_runtime_compact_thread_calls_client_without_protocol_error():
    output = io.StringIO()
    created = []
    runtime = CodexWorkerRuntime(
        client_factory=lambda on_event, codex_model: created.append(FakeCodexClient(on_event, codex_model))
        or created[-1],
        output=output,
    )

    runtime.handle_message(
        make_ui_request(
            "req-compact",
            "compact_thread",
            {"chat_id": "chat-c", "model": "model-a", "thread_id": "thread-1"},
        )
    )

    messages = [decode_worker_line(line + "\n") for line in output.getvalue().splitlines()]
    assert created[0].compacted_threads == ["thread-1"]
    assert not any(item["type"] == "protocol_error" for item in messages)
    assert not any(item["type"] == "error" for item in messages)


def test_worker_runtime_cancel_turn_calls_interrupt_without_protocol_error():
    output = io.StringIO()
    created = []
    runtime = CodexWorkerRuntime(
        client_factory=lambda on_event, codex_model: created.append(FakeCodexClient(on_event, codex_model))
        or created[-1],
        output=output,
    )

    runtime.handle_message(
        make_ui_request(
            "req-cancel",
            "cancel_turn",
            {"chat_id": "chat-c", "model": "model-a", "thread_id": "thread-1", "turn_id": "turn-1"},
        )
    )

    messages = [decode_worker_line(line + "\n") for line in output.getvalue().splitlines()]
    assert created[0].interrupted_turns == [("thread-1", "turn-1")]
    assert not any(item["type"] == "protocol_error" for item in messages)
    assert not any(item["type"] == "error" for item in messages)


def test_worker_runtime_emit_serializes_concurrent_writes():
    output = OverlapDetectingOutput()
    runtime = CodexWorkerRuntime(output=output)

    first = threading.Thread(target=lambda: runtime.emit("pong", {"seq": 1}))
    second = threading.Thread(target=lambda: runtime.emit("pong", {"seq": 2}))

    first.start()
    assert output._first_write_entered.wait(timeout=1)
    second.start()
    first.join(timeout=1)
    second.join(timeout=1)

    assert not first.is_alive()
    assert not second.is_alive()
    assert output.overlapped is False
    assert [decode_worker_line(line)["type"] for line in output.lines] == ["pong", "pong"]


def test_worker_runtime_unsupported_message_type_emits_valid_protocol_error():
    output = io.StringIO()
    runtime = CodexWorkerRuntime(output=output)

    runtime.handle_message(make_ui_request("req-unsupported", "unknown_command", {}))

    messages = [decode_worker_line(line + "\n") for line in output.getvalue().splitlines()]
    assert len(messages) == 1
    assert messages[0]["type"] == "protocol_error"
    assert messages[0]["id"] == "req-unsupported"
    validate_chat_scoped_message(messages[0])


def test_worker_process_source_does_not_import_wx():
    import pathlib

    source = (pathlib.Path(__file__).resolve().parents[1] / "codex_worker_process.py").read_text(encoding="utf-8")
    assert "import wx" not in source
    assert "from wx" not in source


def test_context_only_information_does_not_query_account_or_quota():
    from codex_worker_client import CodexWorkerClient
    import json
    calls = []
    class Client:
        def read_native_usage(self, thread):
            assert thread == "native"
            return {"session_total_tokens": 900}
        def read_account(self, **kwargs):
            calls.append("account")
            return {}
        def read_rate_limits(self):
            calls.append("quota")
            return {}
    output = io.StringIO()
    runtime = CodexWorkerRuntime(client_factory=lambda on_event, codex_model: Client(), output=output)
    pipe = io.StringIO()
    class Process:
        stdin = pipe
        def poll(self):
            return None
    client = CodexWorkerClient(start_reader_threads=False)
    client.process = Process()
    client.read_chat_information(chat_id="chat", model="codex/main",
        identity=["chat", "codex/main", "native", "account"], generation=1, context_only=True)
    request = json.loads(pipe.getvalue())
    assert request['payload']['context_only'] is True
    runtime.handle_message(request)
    result = decode_worker_line(output.getvalue().strip() + "\n")["payload"]
    assert result["native_usage"]["session_total_tokens"] == 900
    assert "account" not in result and "rate_limits" not in result
    assert calls == []


def test_immediate_terminal_events_are_emitted_after_owner_ack_in_order():
    class ImmediateClient(FakeCodexClient):
        def start_turn_items(self, thread_id, items, service_tier=None, **policy):
            for event in [
                CodexEvent(type="turn_started", thread_id=thread_id, turn_id="immediate"),
                CodexEvent(type="item_completed", thread_id=thread_id, turn_id="immediate", phase="final_answer", text="answer"),
                CodexEvent(type="turn_completed", thread_id=thread_id, turn_id="immediate", status="completed"),
            ]:
                self.on_event(event)
            return {"turn":{"id":"immediate"}}
    output = io.StringIO()
    runtime = CodexWorkerRuntime(client_factory=lambda cb, model: ImmediateClient(cb, model), output=output)
    runtime.handle_message(make_ui_request("request", "start_turn", {"chat_id":"chat", "turn_idx":1,"context_generation":2,"question":"second"}))
    messages = [decode_worker_line(line+"\n") for line in output.getvalue().splitlines()]
    assert [m["type"] for m in messages] == ["thread_state", "turn_started_ack", "event", "event", "event"]
    assert [m["payload"]["event"]["type"] for m in messages[2:]] == ["turn_started", "item_completed", "turn_completed"]
    assert all(m["payload"]["turn_idx"] == 1 and m["payload"]["context_generation"] == 2 for m in messages[2:])
    assert not runtime._startup_events


def test_startup_event_overflow_is_explicit_failure_without_cached_final():
    class OverflowClient(FakeCodexClient):
        def start_turn_items(self, thread_id, items, service_tier=None, **policy):
            for _ in range(3):
                self.on_event(CodexEvent(type="item_completed", phase="final_answer", thread_id=thread_id, turn_id="overflow", text="not accepted"))
            return {"turn":{"id":"overflow"}}
    output = io.StringIO()
    runtime = CodexWorkerRuntime(client_factory=lambda cb, model: OverflowClient(cb, model), output=output)
    runtime.MAX_STARTUP_EVENTS = 2
    runtime.handle_message(make_ui_request("request", "start_turn", {"chat_id":"chat", "turn_idx":0,"context_generation":3,"question":"overflow"}))
    messages = [decode_worker_line(line+"\n") for line in output.getvalue().splitlines()]
    assert [m["type"] for m in messages] == ["thread_state", "turn_started_ack", "error"]
    assert messages[-1]["payload"]["context_generation"] == 3
    assert "buffer exceeded" in messages[-1]["payload"]["message"]
    assert not runtime._startup_events


def test_startup_exception_drops_unowned_events_and_preserves_error_generation():
    class ErrorClient(FakeCodexClient):
        def start_turn_items(self, thread_id, items, service_tier=None, **policy):
            self.on_event(CodexEvent(type="item_completed", phase="final_answer", thread_id=thread_id, turn_id="unowned", text="not accepted"))
            raise RuntimeError("failed before owner acknowledgement")
    output = io.StringIO()
    runtime = CodexWorkerRuntime(client_factory=lambda cb, model: ErrorClient(cb, model), output=output)
    runtime.handle_message(make_ui_request("request", "start_turn", {"chat_id":"chat", "turn_idx":0,"context_generation":3,"question":"fail"}))
    messages = [decode_worker_line(line+"\n") for line in output.getvalue().splitlines()]
    assert len(messages) == 1 and messages[0]["type"] == "error"
    assert messages[0]["payload"]["context_generation"] == 3
    assert not runtime._startup_events


@pytest.mark.parametrize("failure_mode", ["exception", "overflow"])
def test_second_start_failure_preserves_prior_turn_completion(failure_mode):
    class PriorClient(FakeCodexClient):
        def start_turn_items(self, thread_id, items, service_tier=None, **policy):
            if not self.started_turns:
                self.started_turns.append((thread_id, items, service_tier))
                return {"turn":{"id":"prior"}}
            self.on_event(CodexEvent(type="turn_completed", thread_id=thread_id, turn_id="prior", status="completed"))
            for _ in range(3):
                self.on_event(CodexEvent(type="item_completed", thread_id=thread_id, turn_id="unowned-new", phase="final_answer", text="discard"))
            if failure_mode == "exception":
                raise RuntimeError("second startup failed")
            return {"turn":{"id":"unowned-new"}}
    output = io.StringIO()
    runtime = CodexWorkerRuntime(client_factory=lambda cb, model: PriorClient(cb, model), output=output)
    runtime.MAX_STARTUP_EVENTS = 2
    runtime.handle_message(make_ui_request("first", "start_turn", {"chat_id":"chat", "turn_idx":0,"context_generation":1,"question":"first"}))
    output.seek(0); output.truncate()
    runtime.handle_message(make_ui_request("second", "start_turn", {"chat_id":"chat", "turn_idx":1,"context_generation":2,"thread_id":"thread-1","question":"second"}))
    messages = [decode_worker_line(line+"\n") for line in output.getvalue().splitlines()]
    assert [m["type"] for m in messages] == (["error", "event"] if failure_mode == "exception" else ["thread_state", "turn_started_ack", "event", "error"])
    completion = next(m["payload"] for m in messages if m["type"] == "event")
    error = next(m["payload"] for m in messages if m["type"] == "error")
    assert completion["event"]["turn_id"] == "prior"
    assert completion["turn_idx"] == 0
    assert completion["context_generation"] == 1
    assert error["turn_idx"] == 1
    assert error["context_generation"] == 2
    assert not runtime._startup_events


@pytest.mark.parametrize("ack", [{"turn": {"id": "turn-1"}}, {"turn_id": "turn-1"}, {"turnId": "turn-1"}, {}])
def test_steer_user_boundary_keeps_old_items_and_two_accepted_owners(ack):
    class SteerClient(FakeCodexClient):
        def steer_turn_items(self, thread_id, turn_id, items):
            self.on_event(CodexEvent(type="item_completed", thread_id=thread_id, turn_id=turn_id,
                item_id="old", phase="final_answer", text="old replay"))
            self.on_event(_event_from_item("item/started", {"threadId": thread_id, "turnId": turn_id,
                "item": {"id": f"user-{items[0]['text']}", "type": "userMessage", "content": items}}))
            self.on_event(_event_from_item("item/completed", {"threadId": thread_id, "turnId": turn_id,
                "item": {"id": f"answer-{items[0]['text']}", "type": "agentMessage",
                    "phase": "final_answer", "text": "new answer"}}))
            return ack
    output = io.StringIO()
    runtime = CodexWorkerRuntime(client_factory=lambda cb, model: SteerClient(cb, model), output=output)
    runtime.handle_message(make_ui_request("first", "start_turn", {"chat_id": "chat", "turn_idx": 0,
        "context_generation": 2, "question": "first"}))
    client = runtime._clients[("chat", "codex/main")]
    client.on_event(CodexEvent(type="item_completed", thread_id="thread-1", turn_id="turn-1",
        item_id="old", phase="final_answer", text="old answer"))
    for idx in range(runtime.MAX_EVENT_SCOPES + 20):
        client.on_event(_event_from_item("item/completed", {"threadId": "thread-1", "turnId": "turn-1",
            "item": {"id": f"tool-{idx}", "type": "commandExecution", "command": "echo tool", "status": "completed"}}))
    assert len(runtime._item_owners) == runtime.MAX_EVENT_SCOPES + 21
    for idx in (1, 2):
        output.seek(0); output.truncate()
        runtime.handle_message(make_ui_request(f"steer-{idx}", "start_turn", {"chat_id": "chat", "turn_idx": idx,
            "context_generation": idx + 1, "thread_id": "thread-1", "turn_id": "turn-1", "should_steer": True,
            "question": f"q{idx}"}))
        messages = [decode_worker_line(line + "\n") for line in output.getvalue().splitlines()]
        assert [message["type"] for message in messages] == ["event", "thread_state", "turn_started_ack", "event", "event"]
        assert messages[0]["payload"]["turn_idx"] == 0
        assert messages[2]["payload"]["turn_id"] == "turn-1"
        assert [message["payload"]["turn_idx"] for message in messages[3:]] == [idx, idx]
        assert all(message["payload"]["context_generation"] == idx + 1 for message in messages[3:])
    client.on_event(CodexEvent(type="turn_completed", thread_id="thread-1", turn_id="turn-1", status="completed"))
    completed = decode_worker_line(output.getvalue().splitlines()[-1] + "\n")["payload"]
    assert completed["turn_idx"] == 2
    assert completed["completion_owners"] == [{"turn_idx": idx, "context_generation": max(2, idx + 1)} for idx in (0, 1, 2)]


@pytest.mark.parametrize("failure_mode", ["exception", "overflow"])
def test_failed_steer_never_reassigns_new_items_and_keeps_prior_completion(failure_mode):
    class SteerClient(FakeCodexClient):
        def steer_turn_items(self, thread_id, turn_id, items):
            self.on_event(_event_from_item("item/completed", {"threadId": thread_id, "turnId": turn_id,
                "item": {"id": "prior-first-final", "type": "agentMessage", "phase": "final_answer", "text": "prior legal final"}}))
            self.on_event(CodexEvent(type="turn_completed", thread_id=thread_id, turn_id=turn_id, status="completed"))
            self.on_event(_event_from_item("item/started", {"threadId": thread_id, "turnId": turn_id,
                "item": {"id": "unaccepted-user", "type": "userMessage", "content": items}}))
            for idx in range(3):
                self.on_event(CodexEvent(type="item_completed", thread_id=thread_id, turn_id=turn_id,
                    item_id=f"unaccepted-{idx}", phase="final_answer", text="discard"))
            if failure_mode == "exception":
                raise RuntimeError("steer failed")
            return {}
    output = io.StringIO()
    runtime = CodexWorkerRuntime(client_factory=lambda cb, model: SteerClient(cb, model), output=output)
    runtime.handle_message(make_ui_request("first", "start_turn", {"chat_id": "chat", "turn_idx": 0,
        "context_generation": 2, "question": "first"}))
    runtime.MAX_STARTUP_EVENTS = 2
    output.seek(0); output.truncate()
    runtime.handle_message(make_ui_request("steer", "start_turn", {"chat_id": "chat", "turn_idx": 1,
        "context_generation": 2, "thread_id": "thread-1", "turn_id": "turn-1", "should_steer": True,
        "question": "second"}))
    messages = [decode_worker_line(line + "\n") for line in output.getvalue().splitlines()]
    events = [message["payload"] for message in messages if message["type"] == "event"]
    assert len(events) == 2 and events[0]["event"]["text"] == "prior legal final"
    assert events[1]["event"]["type"] == "turn_completed"
    assert events[0]["turn_idx"] == 0
    assert events[1]["completion_owners"] == [{"turn_idx": 0, "context_generation": 2}]
    assert any(message["type"] == "error" for message in messages)


def test_steer_without_matching_user_boundary_leaves_unknown_answer_unscoped():
    class SteerClient(FakeCodexClient):
        def steer_turn_items(self, *args):
            return {}
    output = io.StringIO()
    runtime = CodexWorkerRuntime(client_factory=lambda cb, model: SteerClient(cb, model), output=output)
    for idx in (0, 1):
        runtime.handle_message(make_ui_request(str(idx), "start_turn", {"chat_id": "chat", "turn_idx": idx,
            "context_generation": 2, "thread_id": "thread-1", "turn_id": "turn-1",
            "should_steer": bool(idx), "question": f"q{idx}"}))
    client = runtime._clients[("chat", "codex/main")]
    client.on_event(CodexEvent(type="item_completed", thread_id="thread-1", turn_id="turn-1",
        item_id="unknown", phase="final_answer", text="unconfirmed"))
    event = decode_worker_line(output.getvalue().splitlines()[-1] + "\n")["payload"]
    assert "turn_idx" not in event


def test_steer_fallback_without_id_does_not_reuse_expected_turn():
    class Client(NoActiveSteerCodexClient):
        def start_turn_items(self, *args, **kwargs):
            return {}
    output = io.StringIO()
    runtime = CodexWorkerRuntime(client_factory=lambda cb, model: Client(cb, model), output=output)
    runtime.handle_message(make_ui_request("fallback", "start_turn", {"chat_id": "chat", "turn_idx": 0,
        "context_generation": 2, "thread_id": "thread-1", "turn_id": "old", "should_steer": True, "question": "q"}))
    messages = [decode_worker_line(line + "\n") for line in output.getvalue().splitlines()]
    assert messages[-1]["payload"]["turn_id"] == ""


def test_two_acked_steers_with_delayed_user_boundaries_preserve_each_answer_owner():
    class Client(FakeCodexClient):
        def steer_turn_items(self, *args):
            return {}
    output = io.StringIO()
    runtime = CodexWorkerRuntime(client_factory=lambda cb, model: Client(cb, model), output=output)
    for idx in (0, 1, 2):
        runtime.handle_message(make_ui_request(str(idx), "start_turn", {"chat_id": "chat", "turn_idx": idx,
            "context_generation": 2, "thread_id": "thread-1", "turn_id": "turn-1",
            "should_steer": bool(idx), "question": f"q{idx}"}))
        if idx == 0:
            runtime._clients[("chat", "codex/main")].on_event(_event_from_item("item/started", {
                "threadId": "thread-1", "turnId": "turn-1",
                "item": {"id": "old", "type": "agentMessage", "text": "old"}}))
    client = runtime._clients[("chat", "codex/main")]
    output.seek(0); output.truncate()
    client.on_event(_event_from_item("item/completed", {"threadId": "thread-1", "turnId": "turn-1",
        "item": {"id": "unknown-before-boundary", "type": "agentMessage", "phase": "final_answer", "text": "unknown"}}))
    for idx in (1, 2):
        client.on_event(_event_from_item("item/started", {"threadId": "thread-1", "turnId": "turn-1",
            "item": {"id": f"u{idx}", "type": "userMessage", "content": [{"type": "text", "text": f"q{idx}"}]}}))
        client.on_event(_event_from_item("item/completed", {"threadId": "thread-1", "turnId": "turn-1",
            "item": {"id": f"a{idx}", "type": "agentMessage", "phase": "final_answer", "text": f"answer {idx}"}}))
        client.on_event(_event_from_item("item/completed", {"threadId": "thread-1", "turnId": "turn-1",
            "item": {"id": "old", "type": "agentMessage", "phase": "final_answer", "text": "old late"}}))
    events = [decode_worker_line(line + "\n")["payload"] for line in output.getvalue().splitlines()]
    assert [(event["event"]["item_id"], event.get("turn_idx")) for event in events] == [
        ("unknown-before-boundary", None), ("u1", 1), ("a1", 1), ("old", 0),
        ("u2", 2), ("a2", 2), ("old", 0)]


def test_item_ownership_limit_preserves_known_owner_and_rejects_unknown():
    output = io.StringIO()
    runtime = CodexWorkerRuntime(client_factory=lambda cb, model: FakeCodexClient(cb, model), output=output)
    runtime.handle_message(make_ui_request("first", "start_turn", {"chat_id": "chat", "turn_idx": 0,
        "context_generation": 2, "question": "first"}))
    runtime.MAX_EVENT_SCOPES = 2
    client = runtime._clients[("chat", "codex/main")]
    for item_id in ("old", "second", "excess", "old"):
        client.on_event(_event_from_item("item/completed", {"threadId": "thread-1", "turnId": "turn-1",
            "item": {"id": item_id, "type": "agentMessage", "phase": "final_answer", "text": item_id}}))
    messages = [decode_worker_line(line + "\n") for line in output.getvalue().splitlines()]
    events = [message["payload"] for message in messages if message["type"] == "event"]
    assert [event.get("turn_idx") for event in events] == [0, 0, None, 0]
    assert len(runtime._item_owners) == 2
    assert any(message["type"] == "error" and "ownership limit" in message["payload"]["message"] for message in messages)


def test_worker_thread_ack_only_transmits_native_response_configuration():
    output = io.StringIO()
    configuration = {"sandbox": {"type": "dangerFullAccess"}, "approvalPolicy": "on-request"}
    client = FakeCodexClient()
    client.thread_configurations = {"thread-1": configuration}
    runtime = CodexWorkerRuntime(lambda callback, model: client, output)
    runtime.handle_message(make_ui_request("start", "start_turn", {
        "chat_id": "configuration-chat", "turn_idx": 0, "question": "hello",
        "model": "codex/main", "sandbox": "workspace-write"}))
    messages = [decode_worker_line(line + "\n") for line in output.getvalue().splitlines()]
    acks = [item for item in messages if item["type"] in ("thread_state", "turn_started_ack")]
    assert len(acks) == 2
    assert all(item["payload"]["thread_configuration"] == configuration for item in acks)
    runtime.close()


def test_worker_hot_steer_does_not_override_turn_policy():
    output = io.StringIO()
    class Client(FakeCodexClient):
        def start_turn_items(self, thread_id, items, service_tier=None, **policy):
            self.policy = policy
            return super().start_turn_items(thread_id, items, service_tier)
    client = Client()
    runtime = CodexWorkerRuntime(lambda callback, model: client, output)
    payload = {"chat_id": "chat", "turn_idx": 0, "question": "hello", "model": "codex/main",
               "approval_policy": "auto-review", "sandbox": "workspace-write"}
    runtime.handle_message(make_ui_request("first", "start_turn", payload))
    assert client.policy["sandbox"] == "workspace-write"
    runtime.handle_message(make_ui_request("steer", "start_turn", {**payload,
        "thread_id": "thread-1", "turn_id": "turn-1", "should_steer": True, "sandbox": "danger-full-access"}))
    assert len(client.started_turns) == 1
    assert client.policy["sandbox"] == "workspace-write"
    assert len(client.steered_turns) == 1
    runtime.close()
