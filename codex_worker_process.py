from __future__ import annotations

import json
import sys
import threading
import uuid
from collections import OrderedDict
import copy
import traceback
from pathlib import Path
from typing import Any, Callable, TextIO

from codex_client import CodexAppServerClient, CodexEvent, DEFAULT_CODEX_MODEL, _event_from_item, codex_approval_parameters
from codex_native_terminal import CodexTerminalClient
from codex_history import codex_history_account, require_codex_history_owner
from codex_worker_protocol import (
    decode_worker_line,
    encode_worker_message,
    event_to_payload,
    make_worker_event,
)


ClientFactory = Callable[[Callable[[CodexEvent], None], str], CodexAppServerClient]
TERMINAL_INTERACTIONS = {
    "item/tool/requestUserInput",
    "item/commandExecution/requestApproval",
    "item/fileChange/requestApproval",
}


class CodexWorkerRuntime:
    MAX_EVENT_SCOPES = 256
    MAX_STARTUP_EVENTS = 1024
    MAX_STARTUP_EVENT_BYTES = 4 * 1024 * 1024
    MAX_PRIOR_TERMINAL_BYTES = 256 * 1024

    def __init__(self, client_factory: ClientFactory | None = None, output: TextIO | None = None) -> None:
        self.client_factory = client_factory or self._default_client_factory
        self.output = output or sys.stdout
        self._lock = threading.RLock()
        self._client_operation_lock = threading.Lock()
        self._clients: dict[tuple[str, str], Any] = {}
        self._turn_indices: dict[tuple[str, str], Any] = {}
        self._thread_turn_scopes: OrderedDict[tuple[str, str, str], tuple[int, int]] = OrderedDict()
        self._turn_id_scopes: OrderedDict[tuple[str, str, str], tuple[int, int, str] | None] = OrderedDict()
        self._input_request_clients: dict[tuple[str, str], tuple[str, str]] = {}
        self._ambiguous_input_requests: set[tuple[str, str]] = set()
        self._command_requests: dict[tuple[str, str, str], dict] = {}
        self._answered_command_requests: set[tuple[str, str, str]] = set()
        self._active_command_owners: dict[tuple[str, str], tuple] = {}
        self._startup_events: dict[tuple[str, str], dict] = {}
        self._native_owners: OrderedDict[tuple[str, str, str], dict] = OrderedDict()
        self._item_owners: OrderedDict[tuple[str, str, str, str], tuple[int, int, str]] = OrderedDict()
        self._terminal_threads: dict[tuple[str, str], dict] = {}
        self._terminal_turns: dict[tuple[str, str, str], dict] = {}
        self._terminal_interactions: dict[tuple[str, str, str | int], dict] = {}

    def emit(self, message_type: str, payload: dict[str, Any] | None = None, request_id: str | None = None) -> None:
        line = encode_worker_message(make_worker_event(message_type, payload, request_id))
        with self._lock:
            self.output.write(line)
            self.output.flush()

    def handle_message(self, message: dict[str, Any]) -> bool:
        message_type = str(message.get("type") or "")
        if message_type in {"start_turn", "open_terminal", "compact_thread", "read_chat_information"}:
            with self._client_operation_lock:
                handler = {
                    "start_turn": self._handle_start_turn,
                    "open_terminal": self._handle_open_terminal,
                    "compact_thread": self._handle_compact_thread,
                    "read_chat_information": self._handle_read_chat_information,
                }[message_type]
                handler(message)
        elif message_type == "bind_terminal_turn":
            self._bind_terminal_turn(message)
        elif message_type == "retire_terminal":
            self._retire_terminal(message.get("payload") or {})
        elif message_type == "reply_terminal_interaction":
            self._reply_terminal_interaction(message.get("payload") or {})
        elif message_type == "reply_user_input":
            self._handle_reply_user_input(message)
        elif message_type == "reply_command_approval":
            self._handle_reply_command_approval(message)
        elif message_type == "cancel_turn":
            self._handle_cancel_turn(message)
        elif message_type == "ping":
            self.emit("pong", request_id=message.get("id"))
        elif message_type == "shutdown":
            with self._client_operation_lock:
                self.close()
            return False
        else:
            self._emit_protocol_error(message, f"unsupported worker message type: {message_type}")
        return True

    def close(self) -> None:
        with self._lock:
            clients = list(self._clients.values())
            self._clients.clear()
            self._turn_indices.clear()
            self._thread_turn_scopes.clear()
            self._turn_id_scopes.clear()
            self._input_request_clients.clear()
            self._ambiguous_input_requests.clear()
            self._command_requests.clear()
            self._answered_command_requests.clear()
            self._active_command_owners.clear()
            self._startup_events.clear()
            self._native_owners.clear()
            self._item_owners.clear()
            self._terminal_threads.clear()
            self._terminal_turns.clear()
            self._terminal_interactions.clear()
        for client in clients:
            client.close()

    def _client_for(self, chat_id: str, model: str, scope: dict | None = None) -> Any:
        normalized_chat_id = str(chat_id or "").strip()
        normalized_model = str(model or "").strip() or DEFAULT_CODEX_MODEL
        key = (normalized_chat_id, normalized_model)
        scope = scope or {}
        home = Path(scope["native_home"]) if scope.get("native_home") else None
        with self._lock:
            if key not in self._clients:
                client = self.client_factory(
                    lambda event, chat_id=normalized_chat_id, model=normalized_model: self._on_event(
                        chat_id, model, event, client
                    ),
                    normalized_model,
                    **({"native_home": home, "use_native_config": bool(scope.get("native_user_home"))} if home else {}),
                )
                self._clients[key] = client
            client = self._clients[key]
            if home and getattr(client, "_codex_home_dir", None) != home:
                raise RuntimeError("Codex 聊天的原存储已变更，请重新打开该聊天")
            return client

    def _on_event(self, chat_id: str, model: str, event: CodexEvent, source_client=None) -> None:
        with self._lock:
            if source_client is not None and self._clients.get((chat_id, model)) is not source_client:
                return
            terminal = self._terminal_threads.get((chat_id, model))
            if terminal and event.thread_id and event.thread_id != terminal["thread_id"]:
                return
            if event.type == "shared_host_exited":
                if terminal and event.thread_id == terminal["thread_id"]:
                    key = (chat_id, model)
                    active = self._active_command_owners.pop(key, None)
                    self._terminal_threads.pop(key, None)
                    for registry in (self._terminal_turns, self._terminal_interactions, self._command_requests):
                        for pending_key in tuple(registry):
                            if pending_key[:2] == key:
                                registry.pop(pending_key)
                    self.emit("terminal_host_exited", {
                        **terminal, "chat_id": chat_id, "model": model,
                        "turn_id": active[1] if active else "",
                        "turn_idx": active[2] if active else None,
                        "message": event.text,
                    })
                return
            if event.type == "native_title":
                self.emit("event", {"chat_id": chat_id, "model": model, "event": event_to_payload(event)})
                return
            pending = self._startup_events.get((chat_id, model))
            if pending is not None:
                turn_id = str(getattr(event, "turn_id", "") or "").strip()
                prior_scope = self._turn_id_scopes.get((chat_id, model, turn_id))
                event_thread = str(getattr(event, "thread_id", "") or "").strip()
                item_id = str(getattr(event, "item_id", "") or "").strip()
                prior_item = self._item_owners.get((chat_id, model, turn_id, item_id)) if item_id else None
                if turn_id in pending["prior_turn_ids"] and prior_scope is not None and (not event_thread or event_thread == prior_scope[2]) and prior_item is not None:
                    self._dispatch_event(chat_id, model, event)
                    return
                if turn_id in pending["prior_turn_ids"] and prior_scope is not None and (not event_thread or event_thread == prior_scope[2]):
                    if str(getattr(event, "subtype", "") or "") == "userMessage" and prior_item is None:
                        text = self._user_item_text(event)
                        if text.strip() == pending["question"]:
                            pending["boundary_seen"] = True
                    if not pending["boundary_seen"] and turn_id != pending["steer_turn_id"]:
                        size = len(json.dumps(event_to_payload(event), ensure_ascii=False).encode("utf-8"))
                        if (not pending["prior_overflow"] and
                            (len(pending["prior_events"]) >= self.MAX_STARTUP_EVENTS or
                             pending["prior_bytes"] + size > self.MAX_STARTUP_EVENT_BYTES)):
                            pending["overflow"] = True
                            pending["events"].clear()
                            pending["prior_overflow"] = True
                            self.emit("diagnostic", {"chat_id": chat_id, "model": model,
                                "turn_idx": prior_scope[0], "context_generation": prior_scope[1],
                                "phase": "prior_event_preservation", "reason": "buffer_overflow"})
                            pending["prior_events"].clear()
                            pending["prior_bytes"] = 0
                            native = self._native_owners.get((chat_id, model, turn_id))
                            if native is not None:
                                native["ownership_error"] = "Codex prior event preservation overflow; owner attribution unresolved"
                        if pending["prior_overflow"]:
                            # Keep known item routing above. Unknown payloads are
                            # isolated, never guessed into the previous owner.
                            if event.type == "turn_completed" and not any(item.turn_id == turn_id for item in pending["prior_completions"]):
                                terminal = copy.copy(event)
                                terminal.text = terminal.raw_text = ""
                                terminal.data = {"ownership_error": "Codex prior event preservation overflow; owner attribution unresolved"}
                                terminal_bytes = len(json.dumps(event_to_payload(terminal), ensure_ascii=False).encode("utf-8"))
                                if (len(pending["prior_completions"]) >= self.MAX_EVENT_SCOPES or
                                    pending["prior_terminal_bytes"] + terminal_bytes > self.MAX_PRIOR_TERMINAL_BYTES):
                                    self.emit("error", {"chat_id": chat_id, "model": model,
                                        "turn_idx": prior_scope[0], "context_generation": prior_scope[1],
                                        "message": "Codex prior terminal preservation limit exceeded; ownership unresolved"})
                                else:
                                    pending["prior_completions"].append(terminal)
                                    pending["prior_terminal_bytes"] += terminal_bytes
                            return
                        pending["prior_events"].append(event)
                        pending["prior_bytes"] += size
                if turn_id == pending["steer_turn_id"] and prior_scope is not None and (not event_thread or event_thread == prior_scope[2]):
                    if str(getattr(event, "subtype", "") or "") == "userMessage" and prior_item is None:
                        pending["boundary_seen"] = True
                    if not pending["boundary_seen"] and not pending["prior_terminal_seen"]:
                        self._dispatch_event(chat_id, model, event)
                        if event.type == "turn_completed":
                            pending["prior_terminal_seen"] = True
                        return
                if pending["overflow"]:
                    return
                size = len(json.dumps(event_to_payload(event), ensure_ascii=False).encode("utf-8"))
                if len(pending["events"]) >= self.MAX_STARTUP_EVENTS or pending["bytes"] + size > self.MAX_STARTUP_EVENT_BYTES:
                    pending["events"].clear()
                    pending["overflow"] = True
                    return
                pending["events"].append(event)
                pending["bytes"] += size
                return
            if terminal and self._observe_terminal_turn(chat_id, model, terminal, event):
                return
            self._dispatch_event(chat_id, model, event)

    def _handle_open_terminal(self, message):
        payload = dict(message.get("payload") or {})
        chat_id = str(payload.get("chat_id") or "")
        model = str(payload.get("model") or DEFAULT_CODEX_MODEL)
        key = (chat_id, model)
        expected_thread = str(payload.get("thread_id") or "")
        generation = int(payload.get("context_generation") or 0)
        options = self._approval_options(payload)
        scoped_home = Path(payload["native_home"]) if payload.get("native_home") else None
        try:
            if not chat_id:
                raise RuntimeError("缺少 Codex 聊天标识。")
            with self._lock:
                previous = self._clients.get(key)
                binding = self._terminal_threads.get(key)
                if binding and (binding["thread_id"] != expected_thread or binding["context_generation"] != generation):
                    raise RuntimeError("Codex 聊天已更换线程。请重新选择聊天。")
                if binding is None and payload.get("require_existing_terminal"):
                    raise RuntimeError("原 Codex 共享 App Server 无法确认，请检查已有终端。")
                if binding is None and key in self._active_command_owners:
                    raise RuntimeError("此聊天正在使用原运行时。请等待当前回合结束后打开共享终端。")
            if scoped_home is not None:
                self._check_native_paths(payload)
            if binding is not None:
                if scoped_home is not None and Path(binding["home"]) != scoped_home:
                    raise RuntimeError("Codex 聊天的原存储已变更，请重新打开该聊天")
                self._check_native_account(previous, payload)
                endpoint = previous.terminal_endpoint()
            else:
                native_home = scoped_home or getattr(previous, "_codex_home_dir", None)
                private_home = Path.cwd() / ".codex-home"
                if native_home is None and private_home.is_dir():
                    native_home = private_home
                client = CodexTerminalClient(on_event=lambda event: self._on_event(chat_id, model, event, client),
                                             codex_model=model, native_home=native_home,
                                             use_native_config=bool(payload.get("native_user_home")))
                try:
                    endpoint = client.terminal_endpoint()
                    cwd = str(payload.get("cwd") or "")
                    if expected_thread:
                        if scoped_home is not None:
                            require_codex_history_owner(client, expected_thread, cwd, payload.get("native_account"))
                        response = client.resume_thread(expected_thread, service_tier=payload.get("service_tier"),
                                                        cwd=cwd if scoped_home else None, **options)
                    else:
                        response = client.start_thread(cwd, service_tier=payload.get("service_tier"), **options)
                    thread = response.get("thread") or {}
                    thread_id = str(thread.get("id") or "")
                    if not thread_id or (expected_thread and thread_id != expected_thread):
                        raise RuntimeError("Codex 未返回所选原生线程。")
                    if scoped_home is not None and (not thread.get("cwd") or Path(thread["cwd"]).resolve() != Path(cwd).resolve()):
                        raise RuntimeError("Codex 未恢复到原工作目录。")
                    if not expected_thread:
                        # Codex persists the empty rollout when a title is set. Resume can then attach
                        # from a second client before any model request has been made.
                        client.request("thread/name/set", {"threadId": thread_id, "name": payload.get("title") or "新聊天"})
                    binding = {"thread_id": thread_id, "context_generation": generation,
                               "terminal_host_id": uuid.uuid4().hex,
                               "cwd": str(thread.get("cwd") or cwd), "home": str(client._codex_home_dir),
                               "thread_configuration": client.thread_configurations.get(thread_id, {})}
                    with self._lock:
                        self._clients[key] = client
                        self._terminal_threads[key] = binding
                except Exception:
                    client.close()
                    raise
                if previous is not None:
                    if getattr(previous, "_owns_codex_home_dir", False):
                        previous._owns_codex_home_dir = False
                        client._owns_codex_home_dir = True
                    previous.close()
            self.emit("terminal_endpoint", {**endpoint, **binding}, request_id=message.get("id"))
        except Exception as exc:
            self.emit("terminal_endpoint", {"error": str(exc)}, request_id=message.get("id"))

    def _retire_terminal(self, payload):
        chat_id = payload.get("chat_id")
        thread_id = payload.get("thread_id")
        clients = []
        with self._lock:
            for key, binding in tuple(self._terminal_threads.items()):
                if key[0] != chat_id or binding["thread_id"] != thread_id:
                    continue
                self._terminal_threads.pop(key)
                self._active_command_owners.pop(key, None)
                clients.append(self._clients.pop(key))
                for registry in (self._terminal_turns, self._terminal_interactions):
                    for pending in tuple(registry):
                        if pending[:2] == key:
                            registry.pop(pending)
        for client in clients:
            client.close()

    def _observe_terminal_turn(self, chat_id, model, binding, event):
        if not event.turn_id or event.thread_id != binding["thread_id"]:
            return False
        key = (chat_id, model, event.turn_id)
        if key in self._turn_id_scopes:
            return False
        pending = self._terminal_turns.get(key)
        if pending is None:
            if event.type != "turn_started":
                return False
            if len(self._terminal_turns) >= self.MAX_EVENT_SCOPES:
                return True
            pending = self._terminal_turns[key] = {"events": [], "question": "", "bytes": 0, "overflow": False}
        size = len(json.dumps(event_to_payload(event), ensure_ascii=False).encode("utf-8"))
        if (len(pending["events"]) >= self.MAX_STARTUP_EVENTS
                or pending["bytes"] + size > self.MAX_STARTUP_EVENT_BYTES):
            pending["overflow"] = True
        else:
            pending["events"].append(event)
            pending["bytes"] += size
        if not pending["question"] and (event.subtype == "userMessage" or event.type == "turn_completed"):
            pending["question"] = self._user_item_text(event).strip() or "Codex 终端输入"
            self.emit("terminal_turn", {"chat_id": chat_id, "model": model, "turn_id": event.turn_id,
                                        "question": pending["question"], **binding})
        return True

    def _bind_terminal_turn(self, message):
        payload = dict(message.get("payload") or {})
        chat_id, model = str(payload.get("chat_id") or ""), str(payload.get("model") or DEFAULT_CODEX_MODEL)
        thread_id, turn_id = str(payload.get("thread_id") or ""), str(payload.get("turn_id") or "")
        generation, index = payload.get("context_generation"), payload.get("turn_idx")
        key = (chat_id, model, turn_id)
        with self._lock:
            binding = self._terminal_threads.get(key[:2])
            pending = self._terminal_turns.get(key)
            if (not binding or pending is None or thread_id != binding["thread_id"]
                    or generation != binding["context_generation"]):
                return
            self._terminal_turns.pop(key)
            if type(index) is not int or index < 0:
                self._remember_scope(self._turn_id_scopes, key, None)
                return
            value = (index, generation, thread_id)
            self._turn_indices[key[:2]] = index
            self._active_command_owners[key[:2]] = (thread_id, turn_id, index, generation)
            self._remember_scope(self._thread_turn_scopes, (chat_id, model, thread_id), (index, generation))
            self._remember_scope(self._turn_id_scopes, key, value)
            self._remember_scope(self._native_owners, key, {"thread_id": thread_id, "current": value,
                                 "owners": [value], "boundaries": [], "steer_boundary_seen": False})
            for event in pending["events"]:
                self._dispatch_event(chat_id, model, event)
            if pending["overflow"]:
                self._emit_scoped_error(message, "Codex 终端事件超过待处理上限。请检查原生线程。", chat_id, index, model)

    def _reply_terminal_interaction(self, payload):
        key = (payload.get("chat_id"), payload.get("model"), payload.get("request_id"))
        with self._lock:
            pending = self._terminal_interactions.get(key)
            client = self._clients.get(key[:2])
            if pending is None or client is not pending["client"] or pending["submitted"]:
                return
            if any(payload.get(field) != pending[field] for field in (
                    "interaction_id", "thread_id", "turn_id", "turn_idx", "context_generation")):
                return
            current = self._active_command_owners.get(key[:2])
            if current is None or current[:2] != (pending["thread_id"], pending["turn_id"]):
                return
            method = pending["method"]
            if method == "item/tool/requestUserInput":
                answers = payload.get("answers")
                if not isinstance(answers, dict):
                    return
                respond, value = client.respond_tool_request_user_input, answers
            else:
                value = payload.get("decision")
                if value not in pending["decisions"]:
                    return
                respond = (client.respond_file_change_approval if method == "item/fileChange/requestApproval"
                           else client.respond_command_approval)
            pending["submitted"] = True
        try:
            respond(key[2], value)
        except (OSError, RuntimeError):
            # A failed write can occur after the peer accepted it. Only the server's
            # resolved notification or authoritative turn completion retires this request.
            self.emit("terminal_control_unknown", {"chat_id": key[0], "interaction_id": pending["interaction_id"]})

    @staticmethod
    def _user_item_text(event: CodexEvent) -> str:
        data = event.data if isinstance(event.data, dict) else {}
        content = data.get("content")
        content = content if isinstance(content, list) else []
        text = "\n".join(str(part.get("text") or "") for part in content
            if isinstance(part, dict) and part.get("type") in {"text", "inputText"})
        return text or str(data.get("text") or event.text or "")

    def _dispatch_event(self, chat_id: str, model: str, event: CodexEvent) -> None:
        terminal = self._terminal_threads.get((chat_id, model))
        if terminal and event.thread_id == terminal["thread_id"]:
            event = copy.copy(event)
            event.data = dict(event.data or {}, codex_terminal_step=True)
            if (event.type == "agent_message_delta" or
                    (event.type == "item_completed" and event.subtype in {"agentMessage", "commandExecution"})):
                event.data["codex_terminal_snapshot"] = True
            # 0.171 sends ordered WebSocket deltas without a fragment ID. Give each
            # received fragment an identity for the execution store.
            if event.type == "agent_message_delta" and event.offset is None and not event.fragment_id:
                event.fragment_id = uuid.uuid4().hex
        if event.type == "turn_completed" and isinstance(event.data, dict):
            for item in event.data.get("items") or []:
                if isinstance(item, dict) and item.get("id"):
                    self._dispatch_event(chat_id, model, _event_from_item("item/completed", {
                        "threadId": event.thread_id, "turnId": event.turn_id, "item": item,
                    }))
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "model": model,
            "event": event_to_payload(event),
        }
        thread_id = str(getattr(event, "thread_id", "") or "").strip()
        turn_id = str(getattr(event, "turn_id", "") or "").strip()
        key = (chat_id, model)
        request_id = getattr(event, "request_id", None)
        method = str(getattr(event, "method", "") or "")
        event_type = str(getattr(event, "type", "") or "")
        with self._lock:
            scope = None
            known_turn = self._turn_id_scopes.get((chat_id, model, turn_id)) if turn_id else None
            if turn_id and (chat_id, model, turn_id) in self._turn_id_scopes:
                self._turn_id_scopes.move_to_end((chat_id, model, turn_id))
            if known_turn is not None and (not thread_id or known_turn[2] == thread_id):
                scope = known_turn[:2]
            elif thread_id and (not turn_id or (chat_id, model, turn_id) not in self._turn_id_scopes):
                key = (chat_id, model, thread_id)
                scope = self._thread_turn_scopes.get(key)
                if scope is not None:
                    self._thread_turn_scopes.move_to_end(key)
            native = self._native_owners.get((chat_id, model, turn_id)) if turn_id else None
            item_id = str(getattr(event, "item_id", "") or "").strip()
            item_key = (chat_id, model, turn_id, item_id)
            if native is not None and (not thread_id or thread_id == native["thread_id"]):
                owner = self._item_owners.get(item_key) if item_id else None
                if owner is not None:
                    scope = owner[:2]
                else:
                    # Only the accepted user item establishes a steer boundary.
                    if str(getattr(event, "subtype", "") or "") == "userMessage" and item_id:
                        text = self._user_item_text(event)
                        boundaries = native["boundaries"]
                        if boundaries and text.strip() == boundaries[0]["text"]:
                            native["current"] = boundaries.pop(0)["owner"]
                            native["steer_boundary_seen"] = True
                    scope = None if native["boundaries"] and not native["steer_boundary_seen"] else native["current"][:2]
                    relevant_item = str(getattr(event, "subtype", "") or "") in {"userMessage", "agentMessage"} or str(getattr(event, "phase", "") or "") == "final_answer" or event_type == "agent_message_delta"
                    if item_id and scope is not None:
                        answer_item_ids = native.setdefault("answer_item_ids", set())
                        tool_item_ids = native.setdefault("tool_item_ids", set())
                        item_ids = answer_item_ids if relevant_item else tool_item_ids
                        capacity = self.MAX_EVENT_SCOPES if relevant_item else self.MAX_EVENT_SCOPES * 4
                        if len(item_ids) >= capacity:
                            scope = None
                            limit_key = "answer_limit_reported" if relevant_item else "tool_limit_reported"
                            if not native.get(limit_key):
                                native[limit_key] = True
                                self.emit("error" if relevant_item else "diagnostic", {"chat_id": chat_id, "model": model,
                                    "turn_idx": native["current"][0], "context_generation": native["current"][1],
                                    "message": "Codex item ownership limit exceeded"})
                        else:
                            item_ids.add(item_id)
                            self._item_owners[item_key] = native["current"]
                if event_type == "turn_completed":
                    scope = native["owners"][-1][:2]
                    payload["event"]["data"] = dict(payload["event"].get("data") or {})
                    payload["event"]["data"]["ownership_phase"] = "completed"
                    payload["event"]["data"]["accepted_owner_count"] = len(native["owners"])
                    if native["boundaries"]:
                        payload["event"]["text"] = ""
                        payload["event"]["data"]["ownership_error"] = "Accepted input boundary unresolved at native completion"
                    elif native.get("ownership_error"):
                        payload["event"]["data"]["ownership_error"] = native["ownership_error"]
                    payload["completion_owners"] = [
                        {"turn_idx": owner[0], "context_generation": owner[1]}
                        for owner in native["owners"]
                    ]
            if scope is not None:
                payload["turn_idx"], payload["context_generation"] = scope
            terminal = self._terminal_threads.get((chat_id, model))
            if terminal and terminal["thread_id"] == thread_id:
                interaction_key = (chat_id, model, request_id)
                if event_type == "server_request" and method in TERMINAL_INTERACTIONS and request_id is not None:
                    if scope is None or not turn_id:
                        return
                    decisions = (event.params or {}).get("availableDecisions")
                    if not isinstance(decisions, list):
                        decisions = ["accept", "acceptForSession", "decline", "cancel"]
                    pending = self._terminal_interactions.setdefault(interaction_key, {
                        "client": self._clients.get((chat_id, model)), "interaction_id": uuid.uuid4().hex,
                        "thread_id": thread_id, "turn_id": turn_id, "turn_idx": scope[0],
                        "context_generation": scope[1], "method": method, "decisions": decisions, "submitted": False,
                    })
                    payload["interaction_id"] = pending["interaction_id"]
                    self.emit("event", payload)
                    return
                if event_type == "server_request_resolved":
                    pending = self._terminal_interactions.pop(interaction_key, None)
                    if pending is not None:
                        payload["interaction_id"] = pending["interaction_id"]
                        self.emit("event", payload)
                    return
                if event_type == "turn_completed":
                    for pending_key, pending in tuple(self._terminal_interactions.items()):
                        if pending_key[:2] == (chat_id, model) and pending["turn_id"] == turn_id:
                            self._terminal_interactions.pop(pending_key, None)
            if event_type == "server_request" and method == "item/commandExecution/requestApproval" and request_id is not None and scope is not None and thread_id and turn_id:
                request_key = (chat_id, model, str(request_id))
                params = event.params if isinstance(event.params, dict) else {}
                if request_key not in self._answered_command_requests:
                    self._command_requests.setdefault(request_key, {
                        "client": self._clients.get((chat_id, model)), "request_id": request_id,
                        "thread_id": thread_id, "turn_id": turn_id, "turn_idx": scope[0],
                        "context_generation": scope[1], "decisions": params.get("availableDecisions"),
                    })
            if request_id is not None and (method == "item/tool/requestUserInput" or event_type == "server_request"):
                request_key = (chat_id, str(request_id))
                existing_key = self._input_request_clients.get(request_key)
                if existing_key is not None and existing_key != key:
                    self._ambiguous_input_requests.add(request_key)
                    self._input_request_clients.pop(request_key, None)
                elif request_key not in self._ambiguous_input_requests:
                    self._input_request_clients[request_key] = key
            if event_type == "turn_completed":
                active_owner = self._active_command_owners.get((chat_id, model))
                if active_owner is not None and active_owner[:2] == (thread_id, turn_id):
                    self._active_command_owners.pop((chat_id, model), None)
                    client = self._clients.get((chat_id, model))
                    if terminal is None and hasattr(client, "release_idle_thread"):
                        # The app server response arrives through the reader
                        # that dispatched this event. Let that reader run.
                        threading.Thread(
                            target=self._release_completed_thread, args=(key, client, thread_id, payload),
                            daemon=True, name="codex-idle-thread-release",
                        ).start()
                        return
        self.emit("event", payload)

    def _release_completed_thread(self, key, client, thread_id, payload):
        with self._client_operation_lock:
            with self._lock:
                idle = (self._clients.get(key) is client and key not in self._terminal_threads
                        and key not in self._active_command_owners)
            if idle:
                try:
                    client.release_idle_thread(thread_id)
                except (RuntimeError, OSError):
                    # Older app servers may not implement unload. This is the
                    # private stdio process for this chat, with no other client.
                    client._stop_process()
        self.emit("event", payload)

    def _handle_start_turn(self, message: dict[str, Any]) -> None:
        payload = dict(message.get("payload") or {})
        chat_id = str(payload.get("chat_id") or "").strip()
        model = str(payload.get("model") or "").strip() or DEFAULT_CODEX_MODEL
        turn_idx = payload.get("turn_idx")
        context_generation = int(payload.get("context_generation") or 0)
        service_tier = payload.get("service_tier")
        service_tier_arg = service_tier if str(service_tier or "").strip() else None
        if not chat_id:
            self._emit_protocol_error(message, "start_turn requires payload.chat_id")
            return

        startup_key = (chat_id, model)
        with self._lock:
            self._startup_events[startup_key] = {
                "events": [], "bytes": 0, "overflow": False,
                "prior_events": [], "prior_completions": [], "prior_bytes": 0, "prior_terminal_bytes": 0,
                "prior_overflow": False, "question": str(payload.get("question") or
                    "\n".join(str(item.get("text") or "") for item in payload.get("input_items", [])
                        if isinstance(item, dict) and item.get("type") == "text")).strip(),
                "boundary_seen": False, "prior_terminal_seen": False,
                "prior_turn_ids": frozenset(key[2] for key, scope in self._turn_id_scopes.items()
                                             if key[:2] == startup_key and scope is not None),
                "steer_turn_id": str(payload.get("turn_id") or "").strip() if payload.get("should_steer") else "",
            }
        accepted = False
        try:
            self._check_native_paths(payload)
            shared = self._terminal_threads.get(startup_key)
            if shared is None and payload.get("require_existing_terminal"):
                raise RuntimeError("原 Codex 共享 App Server 无法确认，请检查已有终端。")
            client = self._client_for(chat_id, model, payload)
            with self._lock:
                self._turn_indices[(chat_id, model)] = turn_idx

            thread_id = str(payload.get("thread_id") or "").strip()
            exact_resume = bool(payload.get("native_home"))
            options = self._approval_options(payload)
            settings = payload.get("tool_settings") or {}
            if shared is not None and shared["thread_id"] != thread_id:
                raise RuntimeError("Codex 共享终端线程已改动，请重新打开聊天。")
            items = list(payload.get("input_items") or [])
            if not items and payload.get("question"):
                items = [{"type": "text", "text": str(payload.get("question") or "")}]
            should_steer = (bool(payload.get("should_steer")) and bool(thread_id)
                            and bool(str(payload.get("turn_id") or "").strip())
                            and hasattr(client, "steer_turn_items"))
            require_existing_turn = bool(payload.get("require_existing_turn"))
            if require_existing_turn and not should_steer:
                raise RuntimeError("此 Codex 回合已结束或已更换。")
            if shared is None and not should_steer and isinstance(client, CodexAppServerClient):
                client.set_next_launch_model(settings.get("model") or "", settings.get("effort"))
            if exact_resume:
                if not thread_id:
                    raise RuntimeError("缺少要继续的原生 Codex 线程。")
                if should_steer or shared:
                    self._check_native_account(client, payload)
                else:
                    require_codex_history_owner(client, thread_id, payload["cwd"], payload.get("native_account"))
            steered = False
            prepared = False
            resumed = False
            recover_missing_thread = False
            # A saved active flag can outlive the worker. Restore the thread in
            # this process before asking the app server to steer its old turn.
            native_key = (chat_id, model, str(payload.get("turn_id") or "").strip())
            if should_steer and native_key not in self._native_owners:
                if hasattr(client, "prepare_task"):
                    client.prepare_task(payload.get("cwd") or "")
                prepared = True
                try:
                    self._resume_selected_thread(
                        client, thread_id, exact_resume,
                        **options,
                        personality="pragmatic",
                        cwd=payload.get("cwd") or "",
                        service_tier=service_tier_arg,
                    )
                    resumed = True
                except Exception as exc:
                    if require_existing_turn or shared is not None or exact_resume:
                        raise
                    if not (self._is_thread_missing_error(exc) or self._is_rollout_missing_error(exc)):
                        raise
                    should_steer = False
                    recover_missing_thread = True
            if should_steer:
                try:
                    turn_response = client.steer_turn_items(
                        thread_id,
                        str(payload.get("turn_id") or "").strip(),
                        items,
                    )
                    steered = True
                except Exception as exc:
                    if require_existing_turn:
                        raise
                    if self._is_thread_missing_error(exc) or self._is_rollout_missing_error(exc):
                        if shared is not None or exact_resume:
                            raise
                        recover_missing_thread = True
                    elif not self._is_no_active_turn_error(exc):
                        raise
                    should_steer = False
            if not should_steer:
                if not prepared and hasattr(client, "prepare_task"):
                    client.prepare_task(payload.get("cwd") or "")
                if recover_missing_thread:
                    thread_id = self._start_thread(client, payload, service_tier_arg)
                    items = self._recovery_input_items(payload, items)
                elif not thread_id:
                    thread_id = self._start_thread(client, payload, service_tier_arg)
                elif not resumed and not shared and hasattr(client, "resume_thread"):
                    try:
                        self._resume_selected_thread(
                            client, thread_id, exact_resume,
                            **options,
                            personality="pragmatic",
                            cwd=payload.get("cwd") or "",
                            service_tier=service_tier_arg,
                        )
                    except Exception as exc:
                        if exact_resume or payload.get("settings_force_new") or not (self._is_thread_missing_error(exc) or self._is_rollout_missing_error(exc)):
                            raise
                        thread_id = self._start_thread(client, payload, service_tier_arg)
                        items = self._recovery_input_items(payload, items)
                if settings.get("model"):
                    options.update(model=settings["model"], effort=settings.get("effort"),
                                   collaboration_mode=settings.get("mode"), turn_speed=settings.get("speed"))
                turn_response = client.start_turn_items(thread_id, items, service_tier=service_tier_arg, **options)
            turn_id = self._extract_id(turn_response, "turn", "turn_id")
            if steered and not turn_id:
                turn_id = str(payload.get("turn_id") or "").strip()
            if turn_id and isinstance(turn_idx, int):
                with self._lock:
                    key = (chat_id, model, turn_id)
                    value = (turn_idx, context_generation, thread_id)
                    overflow = self._startup_events[startup_key]["overflow"]
                    native = self._native_owners.get(key)
                    if not overflow:
                        if native is not None and native["thread_id"] != thread_id:
                            raise RuntimeError("Codex native turn identity conflicts with accepted owner")
                        if native is not None and len(native["owners"]) >= self.MAX_EVENT_SCOPES:
                            raise RuntimeError("Codex accepted input owner limit exceeded")
                        self._active_command_owners[(chat_id, model)] = (thread_id, turn_id, turn_idx, context_generation)
                        self._remember_scope(self._thread_turn_scopes, (chat_id, model, thread_id), (turn_idx, context_generation))
                        if native is not None and native["thread_id"] == thread_id:
                            native["owners"].append(value)
                            input_text = "\n".join(str(item.get("text") or "") for item in items
                                                   if isinstance(item, dict) and item.get("type") == "text")
                            native["boundaries"].append({"owner": value, "text": input_text.strip()})
                        else:
                            if key in self._turn_id_scopes and self._turn_id_scopes[key] != value:
                                self._remember_scope(self._turn_id_scopes, key, None)
                            else:
                                self._remember_scope(self._turn_id_scopes, key, value)
                                self._remember_scope(self._native_owners, key, {"thread_id": thread_id, "current": value, "owners": [value], "boundaries": [], "steer_boundary_seen": False})
            self.emit(
                "thread_state",
                {
                    "chat_id": chat_id,
                    "turn_idx": turn_idx,
                    "model": model,
                    "thread_id": thread_id,
                    "codex_home": str(getattr(client, "_codex_home_dir", "") or ""),
                    "cwd": str(payload.get("cwd") or ""),
                    "thread_configuration": dict(getattr(client, "thread_configurations", {}).get(thread_id, {})),
                    "turn_id": turn_id,
                    "context_generation": context_generation,
                    "active": True,
                },
                request_id=message.get("id"),
            )
            self.emit(
                "turn_started_ack",
                {
                    "chat_id": chat_id,
                    "turn_idx": turn_idx,
                    "model": model,
                    "thread_id": thread_id,
                    "thread_configuration": dict(getattr(client, "thread_configurations", {}).get(thread_id, {})),
                    "turn_id": turn_id,
                    "context_generation": context_generation,
                    "active": True,
                },
                request_id=message.get("id"),
            )
            accepted = True
        except Exception as exc:
            self._emit_scoped_error(message, str(exc), chat_id, turn_idx, model)
        finally:
            # Keep the lock through the flush: newly arriving frames cannot
            # overtake earlier frames or the authoritative request ack.
            with self._lock:
                pending = self._startup_events.pop(startup_key, None)
                if accepted and pending is not None:
                    if pending["overflow"]:
                        for event in pending["prior_events"]:
                            self._dispatch_event(chat_id, model, event)
                        for event in pending["prior_completions"]:
                            self._dispatch_event(chat_id, model, event)
                        self._emit_scoped_error(message, "Codex startup event buffer exceeded its limit", chat_id, turn_idx, model)
                    else:
                        for event in pending["events"]:
                            self._on_event(chat_id, model, event)
                elif pending is not None:
                    for event in pending["prior_events"]:
                        self._dispatch_event(chat_id, model, event)
                    for event in pending["prior_completions"]:
                        self._dispatch_event(chat_id, model, event)
                    shared = self._terminal_threads.get(startup_key)
                    if shared is not None:
                        for event in pending["events"]:
                            self._observe_terminal_turn(chat_id, model, shared, event)

    def _remember_scope(self, scopes: OrderedDict, key: tuple, value: tuple | None) -> None:
        scopes.pop(key, None)
        scopes[key] = value
        while len(scopes) > self.MAX_EVENT_SCOPES:
            retired_key, _ = scopes.popitem(last=False)
            if scopes is self._native_owners:
                for item_key in list(self._item_owners):
                    if item_key[:3] == retired_key:
                        self._item_owners.pop(item_key, None)

    @staticmethod
    def _approval_options(payload):
        if payload.get("native_user_home"):
            return {}
        return codex_approval_parameters(payload.get("approval_policy"), payload.get("sandbox"))

    @staticmethod
    def _check_native_paths(payload):
        home = payload.get("native_home")
        if not home:
            return
        if not Path(home).is_dir():
            raise RuntimeError(f"Codex 原会话存储目录不可用：{home}")
        cwd = payload.get("cwd") or ""
        if not cwd or not Path(cwd).is_dir():
            raise RuntimeError(f"Codex 原会话工作目录不可用：{cwd}")

    @staticmethod
    def _check_native_account(client, payload):
        account = payload.get("native_account")
        if account and codex_history_account(client) != account:
            raise RuntimeError("Codex 原生会话属于之前的账号，请切回该账号后刷新")

    @staticmethod
    def _resume_selected_thread(client, thread_id, exact_resume, **options):
        result = client.resume_thread(thread_id, **options)
        if exact_resume:
            thread = result.get("thread") or {}
            if (thread.get("id") != thread_id or not thread.get("cwd")
                    or Path(thread["cwd"]).resolve() != Path(options["cwd"]).resolve()):
                raise RuntimeError("Codex 未返回原会话线程与工作目录。")

    def _start_thread(self, client: Any, payload: dict[str, Any], service_tier_arg: str | None) -> str:
        thread_response = client.start_thread(
            cwd=payload.get("cwd") or "",
            **codex_approval_parameters(payload.get("approval_policy"), payload.get("sandbox")),
            personality="pragmatic",
            service_tier=service_tier_arg,
        )
        return self._extract_id(thread_response, "thread", "thread_id")

    def _recovery_input_items(self, payload: dict[str, Any], items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        prompt = self._build_rollout_recovery_prompt(
            list(payload.get("history_turns") or []),
            str(payload.get("question") or ""),
        )
        if not prompt:
            return items
        non_text_items = [item for item in items if not (isinstance(item, dict) and item.get("type") == "text")]
        return [{"type": "text", "text": prompt}, *non_text_items]

    @staticmethod
    def _build_rollout_recovery_prompt(history_turns: list[dict[str, Any]], question: str) -> str:
        clean_question = str(question or "").strip()
        transcript_parts: list[str] = []
        for turn in history_turns or []:
            if not isinstance(turn, dict):
                continue
            prior_question = str(turn.get("question") or "").strip()
            prior_answer = str(turn.get("answer_md") or "").strip()
            if prior_answer == "正在请求...":
                prior_answer = ""
            if prior_question:
                transcript_parts.append(f"用户：{prior_question}")
            if prior_answer:
                transcript_parts.append(f"Codex：{prior_answer}")
        if not transcript_parts:
            return clean_question
        transcript = "\n".join(transcript_parts)
        return (
            "下面是当前聊天在本地保存的历史记录，请把它当作本次会话上下文继续：\n"
            f"{transcript}\n\n"
            "请基于以上上下文继续回答下面这个新问题：\n"
            f"{clean_question}"
        )

    @staticmethod
    def _error_text(exc: Exception | str) -> str:
        return str(exc or "").strip().lower()

    @classmethod
    def _is_thread_missing_error(cls, exc: Exception | str) -> bool:
        text = cls._error_text(exc)
        return "thread not found" in text or "unknown thread" in text

    @classmethod
    def _is_rollout_missing_error(cls, exc: Exception | str) -> bool:
        return "no rollout found" in cls._error_text(exc)

    @classmethod
    def _is_no_active_turn_error(cls, exc: Exception | str) -> bool:
        return "no active turn to steer" in cls._error_text(exc)

    def _handle_reply_command_approval(self, message: dict[str, Any]) -> None:
        payload = dict(message.get("payload") or {})
        key = (str(payload.get("chat_id") or ""), str(payload.get("model") or ""), str(payload.get("request_id")))
        with self._lock:
            pending = self._command_requests.get(key)
            if pending is None:
                return
            client = self._clients.get(key[:2])
            if client is not pending["client"]:
                self._command_requests.pop(key, None)
                return
            if any(payload.get(field) != pending[field] for field in ("thread_id", "turn_id", "turn_idx", "context_generation")):
                return
            scope = self._turn_id_scopes.get((key[0], key[1], pending["turn_id"]))
            if scope != (pending["turn_idx"], pending["context_generation"], pending["thread_id"]):
                return
            if self._thread_turn_scopes.get((key[0], key[1], pending["thread_id"])) != scope[:2]:
                return
            if self._active_command_owners.get(key[:2]) != (pending["thread_id"], pending["turn_id"], pending["turn_idx"], pending["context_generation"]):
                return
            decision = payload.get("decision")
            allowed = pending["decisions"] if isinstance(pending["decisions"], list) else ["accept", "decline"]
            if decision not in ("accept", "decline", "cancel") or decision not in allowed:
                return
            self._command_requests.pop(key, None)
            self._answered_command_requests.add(key)
            try:
                client.respond_command_approval(pending["request_id"], decision)
            except Exception as exc:
                self._emit_scoped_error(message, str(exc), key[0], pending["turn_idx"], key[1])

    def _handle_reply_user_input(self, message: dict[str, Any]) -> None:
        payload = dict(message.get("payload") or {})
        chat_id = str(payload.get("chat_id") or "").strip()
        request_id = payload.get("request_id")
        if not chat_id:
            self._emit_protocol_error(message, "reply_user_input requires payload.chat_id")
            return
        key = self._client_key_for_reply(chat_id, request_id)
        if key is None:
            self.emit(
                "error",
                {
                    "chat_id": chat_id,
                    "request_id": request_id,
                    "message": "cannot route reply_user_input to a unique Codex client",
                },
                request_id=message.get("id"),
            )
            return
        client = self._clients[key]
        try:
            client.respond_tool_request_user_input(payload.get("request_id"), dict(payload.get("answers") or {}))
        except Exception as exc:
            turn_idx = None
            model = DEFAULT_CODEX_MODEL
            with self._lock:
                turn_idx = self._turn_indices.get(key)
                model = key[1] if len(key) > 1 else DEFAULT_CODEX_MODEL
            self._emit_scoped_error(message, str(exc), chat_id, turn_idx, model)

    def _handle_compact_thread(self, message: dict[str, Any]) -> None:
        payload = dict(message.get("payload") or {})
        chat_id = str(payload.get("chat_id") or "").strip()
        model = str(payload.get("model") or "").strip() or DEFAULT_CODEX_MODEL
        thread_id = str(payload.get("thread_id") or "").strip()
        if not chat_id:
            self._emit_protocol_error(message, "compact_thread requires payload.chat_id")
            return
        if not thread_id:
            self._emit_scoped_error(message, "compact_thread requires payload.thread_id", chat_id, None, model)
            return
        try:
            self._check_native_paths(payload)
            client = self._client_for(chat_id, model, payload)
            if payload.get("native_home"):
                require_codex_history_owner(client, thread_id, payload["cwd"], payload.get("native_account"))
                client.resume_thread(thread_id, cwd=payload["cwd"], **self._approval_options(payload))
            client.compact_thread(thread_id)
        except Exception as exc:
            self._emit_scoped_error(message, str(exc), chat_id, None, model)

    def _handle_read_chat_information(self, message: dict[str, Any]) -> None:
        payload = dict(message.get("payload") or {})
        chat_id = str(payload.get("chat_id") or "").strip()
        model = str(payload.get("model") or "").strip() or DEFAULT_CODEX_MODEL
        if not chat_id:
            self._emit_protocol_error(message, "read_chat_information requires payload.chat_id")
            return
        result: dict[str, Any] = {"chat_id": chat_id, "model": model, "identity": payload.get("identity"),
                                  "generation": payload.get("generation"),
                                  "context_only": bool(payload.get("context_only"))}
        try:
            client = self._client_for(chat_id, model, payload)
            self._check_native_account(client, payload)
        except Exception as exc:
            result["usage_error"] = str(exc)
            result["account_error"] = str(exc)
            result["rate_limits_error"] = str(exc)
        else:
            identity = payload.get("identity") or []
            if len(identity) > 2 and identity[2]:
                try:
                    result["native_usage"] = client.read_native_usage(str(identity[2]))
                except Exception as exc:
                    result["usage_error"] = str(exc)
            if result["context_only"]:
                self.emit("chat_information", result, request_id=message.get("id"))
                return
            try:
                result["account"] = client.read_account(refresh_token=False)
            except Exception as exc:
                result["account_error"] = str(exc)
            try:
                result["rate_limits"] = client.read_rate_limits()
            except Exception as exc:
                result["rate_limits_error"] = str(exc)
        self.emit("chat_information", result, request_id=message.get("id"))

    def _handle_cancel_turn(self, message: dict[str, Any]) -> None:
        payload = dict(message.get("payload") or {})
        chat_id = str(payload.get("chat_id") or "").strip()
        model = str(payload.get("model") or "").strip() or DEFAULT_CODEX_MODEL
        thread_id = str(payload.get("thread_id") or "").strip()
        turn_id = str(payload.get("turn_id") or "").strip()
        if not chat_id:
            self._emit_protocol_error(message, "cancel_turn requires payload.chat_id")
            return
        if not thread_id or not turn_id:
            self._emit_scoped_error(message, "cancel_turn requires payload.thread_id and payload.turn_id", chat_id, None, model)
            return
        try:
            client = self._client_for(chat_id, model)
            if (chat_id, model) in self._terminal_threads:
                with self._lock:
                    current = self._active_command_owners.get((chat_id, model))
                    if current is None or current[:2] != (thread_id, turn_id):
                        return
            if hasattr(client, "interrupt_turn"):
                client.interrupt_turn(thread_id, turn_id)
            else:
                client.cancel_turn(thread_id, turn_id)
        except Exception as exc:
            self._emit_scoped_error(message, str(exc), chat_id, None, model)

    @staticmethod
    def _default_client_factory(on_event: Callable[[CodexEvent], None], codex_model: str, **options) -> CodexAppServerClient:
        return CodexAppServerClient(on_event=on_event, codex_model=codex_model, unload_idle_threads=True, **options)

    @staticmethod
    def _extract_id(response: dict[str, Any], object_key: str, flat_key: str) -> str:
        if not isinstance(response, dict):
            return ""
        nested = response.get(object_key)
        if isinstance(nested, dict) and nested.get("id"):
            return str(nested.get("id") or "")
        camel_key = object_key + "Id"
        return str(response.get(flat_key) or response.get(camel_key) or response.get("id") or "")

    def _client_key_for_reply(self, chat_id: str, request_id: Any) -> tuple[str, str] | None:
        if not chat_id:
            return None
        with self._lock:
            if request_id is not None:
                request_key = (chat_id, str(request_id))
                if request_key in self._ambiguous_input_requests:
                    return None
                mapped_key = self._input_request_clients.get(request_key)
                if mapped_key is not None:
                    return mapped_key
            matching_keys = [key for key in self._clients if key[0] == chat_id]
            if len(matching_keys) == 1:
                return matching_keys[0]
            return None

    def _emit_scoped_error(
        self,
        message: dict[str, Any],
        error_message: str,
        chat_id: str,
        turn_idx: Any,
        model: str,
    ) -> None:
        self.emit(
            "error",
            {
                "chat_id": chat_id,
                "turn_idx": turn_idx,
                "context_generation": int((message.get("payload") or {}).get("context_generation") or 0),
                "model": model,
                "message": error_message,
            },
            request_id=message.get("id"),
        )

    def _emit_protocol_error(self, message: dict[str, Any], error_message: str) -> None:
        self.emit("protocol_error", {"message": error_message}, request_id=message.get("id"))


def main() -> int:
    from worker_launcher import configure_utf8_stdio

    configure_utf8_stdio()
    runtime = CodexWorkerRuntime()
    runtime.emit("ready")
    try:
        for line in sys.stdin:
            try:
                if not runtime.handle_message(decode_worker_line(line)):
                    break
            except Exception as exc:
                runtime.emit(
                    "fatal",
                    {
                        "message": str(exc),
                        "traceback": traceback.format_exc(),
                    },
                )
    finally:
        runtime.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
