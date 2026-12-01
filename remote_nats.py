from __future__ import annotations

from agy_acp import AGY_MODEL_ID, AGY_WORKSPACE_CAPABILITY

import hashlib
import os
import time
import asyncio
from collections.abc import Callable
import contextlib
import json
import threading
import uuid
from typing import Any

from remote_nats_protocol import (
    FILE_EVENT_TYPES,
    NatsSubjects,
    build_error_response,
    build_response_event,
    encode_payload,
    decode_payload,
    validate_v2_durable,
    make_event_id,
    validate_v2_ephemeral,
    rpc_reply_subject,
    RPC_CAPABILITY,
    NOTIFY_CAPABILITY,
    NOTIFY_FEED_CAPABILITY,
    NOTIFY_KINDS,
    compact_notification,
    feed_bound_fact,
    canonical_durable_hash,
)


Callback = Callable[[dict[str, Any]], tuple[int, dict[str, Any]]]
CallbackInvoker = Callable[[Callable[[], tuple[int, dict[str, Any]]]], tuple[int, dict[str, Any]]]


TOOL_SETTINGS_CAPABILITY = "tool-settings-v1"


class RemoteNatsTransport:
    def __init__(
        self,
        *,
        pair_id: str,
        token: str,
        jetstream: Any | None = None,
        on_message: Callback | None = None,
        on_new_chat: Callback | None = None,
        on_agy_configure: Callback | None = None,
        on_tool_settings_get: Callback | None = None,
        on_tool_settings_set: Callback | None = None,
        on_reply_request: Callback | None = None,
        on_state: Callback | None = None,
        on_rename_chat: Callback | None = None,
        on_history_mutation: Callback | None = None,
        on_update_settings: Callback | None = None,
        on_speed_options: Callback | None = None,
        on_set_speed: Callback | None = None,
        on_clear_context: Callback | None = None,
        on_model_list: Callable[[], tuple[int, dict[str, Any]]] | None = None,
        on_common_commands_list: Callable[[], tuple[int, dict[str, Any]]] | None = None,
        on_common_commands_create: Callback | None = None,
        on_common_commands_update: Callback | None = None,
        on_common_commands_delete: Callback | None = None,
        on_common_commands_pin: Callback | None = None,
        on_common_commands_unpin: Callback | None = None,
        on_common_commands_move_up: Callback | None = None,
        on_common_commands_move_down: Callback | None = None,
        on_history_list: Callable[[], tuple[int, dict[str, Any]]] | None = None,
        on_history_page: Callback | None = None,
        on_history_read: Callback | None = None,
        on_chat_read_changed: Callback | None = None,
        on_execution_page: Callback | None = None,
        on_chat_information: Callback | None = None,
        on_notes_changes: Callback | None = None,
        on_notes_bulk_docs: Callback | None = None,
        on_file_command: Callback | None = None,
        event_loop: asyncio.AbstractEventLoop | None = None,
        invoke_callback: CallbackInvoker | None = None,
        durable_store: Any | None = None,
        desktop_password: str = "",
        chat_attachment_support: bool = False,
    ) -> None:
        self.subjects = NatsSubjects.from_pair_id(pair_id)
        self.token = token
        self.desktop_password = desktop_password
        self.jetstream = jetstream
        self._loop = event_loop
        self.on_message = on_message
        self.on_new_chat = on_new_chat
        self.on_agy_configure = on_agy_configure
        self.on_tool_settings_get = on_tool_settings_get
        self.on_tool_settings_set = on_tool_settings_set
        self.on_reply_request = on_reply_request
        self.on_state = on_state
        self.on_rename_chat = on_rename_chat
        self.on_history_mutation = on_history_mutation
        self.on_update_settings = on_update_settings
        self.on_speed_options = on_speed_options
        self.on_set_speed = on_set_speed
        self.on_clear_context = on_clear_context
        self.on_model_list = on_model_list
        self.on_common_commands_list = on_common_commands_list
        self.on_common_commands_create = on_common_commands_create
        self.on_common_commands_update = on_common_commands_update
        self.on_common_commands_delete = on_common_commands_delete
        self.on_common_commands_pin = on_common_commands_pin
        self.on_common_commands_unpin = on_common_commands_unpin
        self.on_common_commands_move_up = on_common_commands_move_up
        self.on_common_commands_move_down = on_common_commands_move_down
        self.on_history_list = on_history_list
        self.on_history_page = on_history_page
        self.on_history_read = on_history_read
        self.on_chat_read_changed = on_chat_read_changed
        self.on_execution_page = on_execution_page
        self.on_chat_information = on_chat_information
        self.on_notes_changes = on_notes_changes
        self.on_notes_bulk_docs = on_notes_bulk_docs
        self.on_file_command = on_file_command
        self._invoke_callback = invoke_callback
        self.durable_store = durable_store
        self.chat_attachment_support = chat_attachment_support
        self.protocol_version = 1
        self.connection_epoch = uuid.uuid4().hex
        self._sessions: dict[tuple[str, str], tuple[int, str]] = {}
        self._agy_workspace_sessions: set[tuple[str, str]] = set()
        self._tool_settings_sessions: set[tuple[str, str]] = set()
        self._outbox_locks = {lane: asyncio.Lock() for lane in ("notification", "other")}
        self._outbox_tasks: dict[str, asyncio.Task] = {}
        self._outbox_maintenance_after = 0.0
        self._outbox_maintenance_domain = 0
        self._outbox_delays = {lane: 0.25 for lane in self._outbox_locks}
        self._nats_client: Any | None = None
        self._command_subscription: Any | None = None
        self._rpc_subscription: Any | None = None
        self.notification_incarnation = ""
        self._thread: threading.Thread | None = None
        self._started = threading.Event()
        self._startup_error: BaseException | None = None
        self._stop_requested = False

    async def initialize_streams(self) -> None:
        if self.jetstream is None:
            return

        await self._ensure_stream(
            name=self.subjects.command_stream,
            subjects=[self.subjects.commands],
        )
        await self._ensure_stream(
            name=self.subjects.event_stream,
            subjects=[self.subjects.events, self.subjects.files],
        )
        # Only MC manages this stream. Existing policy is updated and read back;
        # a phone must never widen these limits during consumer setup.
        policy = dict(name=self.subjects.notification_stream, subjects=[self.subjects.notifications],
                      storage="file", max_age=7 * 24 * 3600, max_bytes=32 * 1024 * 1024, max_msgs=20000)
        try:
            await self.jetstream.stream_info(self.subjects.notification_stream)
        except Exception:
            await self.jetstream.add_stream(**policy)
        else:
            await self.jetstream.update_stream(**policy)
        info = await self.jetstream.stream_info(self.subjects.notification_stream)
        config = getattr(info, "config", None)
        if config is not None and any(getattr(config, key) != value for key, value in
                (("max_age", policy["max_age"]), ("max_bytes", policy["max_bytes"]), ("max_msgs", policy["max_msgs"]))):
            raise RuntimeError("NOTIFICATION_STREAM_POLICY_MISMATCH")
        self.notification_incarnation = str(getattr(info, "created", ""))

    async def _ensure_stream(self, *, name: str, subjects: list[str]) -> None:
        stream_info = getattr(self.jetstream, "stream_info", None)
        if callable(stream_info):
            try:
                await stream_info(name)
                return
            except Exception:
                pass

        await self.jetstream.add_stream(
            name=name,
            subjects=subjects,
            storage="file",
        )

    async def start(self, url: str = "nats://127.0.0.1:4222") -> None:
        import nats

        credentials = {"user": "mc", "password": self.desktop_password} if self.desktop_password else {"token": self.token}
        self._nats_client = await nats.connect(url, **credentials)
        self.jetstream = self._nats_client.jetstream()
        await self.initialize_streams()
        self._rpc_subscription = await self._nats_client.subscribe(self.subjects.rpc, cb=self._handle_rpc_message)
        await self._nats_client.flush()
        # Coordinated cutover never resumes the legacy retained command queue.
        # Unknown business outcomes are reconciled by operation identity.
        self._start_outbox_workers()

    def start_threaded(self, url: str = "nats://127.0.0.1:4222", timeout: float = 10) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._started.clear()
        self._startup_error = None
        self._stop_requested = False

        def _runner() -> None:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            self.set_event_loop(loop)
            try:
                loop.run_until_complete(self.start(url))
                self._started.set()
                loop.run_forever()
            except BaseException as exc:
                self._startup_error = exc
                self._started.set()
            finally:
                with contextlib.suppress(Exception):
                    loop.run_until_complete(self._close_async())
                self.set_event_loop(None)
                loop.close()

        self._thread = threading.Thread(target=_runner, name="remote-nats", daemon=True)
        self._thread.start()
        if not self._started.wait(timeout):
            self.stop()
            raise TimeoutError("NATS transport did not start")
        if self._startup_error is not None:
            raise RuntimeError(f"NATS transport failed to start: {self._startup_error}") from self._startup_error

    async def _handle_nats_message(self, message: Any) -> None:
        try:
            payload = json.loads(bytes(message.data).decode("utf-8"))
            if isinstance(payload, dict):
                await self.handle_command(payload)
            ack = getattr(message, "ack", None)
            if callable(ack):
                result = ack()
                if asyncio.iscoroutine(result):
                    await result
        except Exception:
            nak = getattr(message, "nak", None)
            if callable(nak):
                result = nak()
                if asyncio.iscoroutine(result):
                    await result

    async def _handle_rpc_message(self, message: Any) -> None:
        try:
            payload = decode_payload(bytes(message.data))
            body = payload.get("body") if isinstance(payload.get("body"), dict) else {}
            expected = rpc_reply_subject(self.subjects.pair_id,
                str(payload.get("device_id") or body.get("device_id") or ""),
                str(payload.get("session_id") or body.get("session_id") or ""), str(payload.get("id") or ""))
            # A client cannot trick MC into publishing to an arbitrary subject.
            if payload.get("reply_subject") != expected:
                return
            await self.handle_command(payload, reply_subject=expected)
        except (ValueError, TypeError):
            return

    async def handle_command(self, payload: dict[str, Any], *, reply_subject: str = "") -> None:
        request_id = str(payload.get("id") or "")
        chat_id = str(payload.get("chat_id") or "")
        body_payload = payload.get("body") if isinstance(payload.get("body"), dict) else {}
        device_id = str(payload.get("device_id") or body_payload.get("device_id") or "").strip()
        session_id = str(payload.get("session_id") or body_payload.get("session_id") or "").strip()
        session_key = (device_id, session_id)
        negotiated_version, negotiated_epoch = self._sessions.get(session_key, (1, ""))
        try:
            if reply_subject and str(payload.get("type") or "").lower() != "hello" and negotiated_version != 2:
                raise ValueError("V2_HANDSHAKE_REQUIRED")
            if str(payload.get("type") or "").lower() == "hello":
                offered = payload.get("protocol_versions", body_payload.get("protocol_versions", []))
                can_negotiate_v2 = (
                    device_id
                    and session_id
                    and isinstance(offered, list)
                    and 2 in offered
                    and self.durable_store is not None
                    and getattr(self.durable_store, "v2_writes_enabled", False)
                )
                negotiated_version = 2 if can_negotiate_v2 else 1
                negotiated_epoch = uuid.uuid4().hex if negotiated_version == 2 else ""
                self._sessions[session_key] = (negotiated_version, negotiated_epoch)
                self.protocol_version = max((state[0] for state in self._sessions.values()), default=1)
                if negotiated_version == 2 and reply_subject:
                    # Build canonical-final gaps before a new installation takes
                    # its enable baseline, rather than making old answers new.
                    await asyncio.to_thread(self._prepare_notification_facts)
                watermark = (
                    self.durable_store.paired_feed_high_water(
                        pair_id=self.subjects.pair_id,
                        domain="events",
                    )
                    if negotiated_version == 2
                    else {}
                )
                capabilities = ["canonical-owner", "durable-outbox", "replay", "lightweight-readiness",
                                RPC_CAPABILITY, NOTIFY_CAPABILITY]
                if self.durable_store is not None:
                    capabilities.append(NOTIFY_FEED_CAPABILITY)
                if self.chat_attachment_support and negotiated_version == 2 and reply_subject:
                    capabilities.append("chat-attachments-v1")
                client_capabilities = payload.get("capabilities", body_payload.get("capabilities", []))
                self._agy_workspace_sessions.discard(session_key)
                if (self.on_agy_configure and negotiated_version == 2 and reply_subject
                        and isinstance(client_capabilities, list) and AGY_WORKSPACE_CAPABILITY in client_capabilities):
                    self._agy_workspace_sessions.add(session_key)
                    capabilities.append(AGY_WORKSPACE_CAPABILITY)
                self._tool_settings_sessions.discard(session_key)
                if (self.on_tool_settings_get and self.on_tool_settings_set and negotiated_version == 2 and reply_subject
                        and isinstance(client_capabilities, list) and TOOL_SETTINGS_CAPABILITY in client_capabilities):
                    self._tool_settings_sessions.add(session_key)
                    capabilities.append(TOOL_SETTINGS_CAPABILITY)
                event = build_response_event(request_id=request_id, status=200, body={
                    "accepted": True, "protocol_version": negotiated_version,
                    "capabilities": capabilities,
                    "notification_incarnation": self.notification_incarnation,
                    "epoch": negotiated_epoch,
                    **watermark,
                }, chat_id=chat_id)
                await self._publish_response(event, reply_subject)
                return
            if negotiated_version == 2 and payload.get("epoch") != negotiated_epoch:
                raise ValueError("STALE_EPOCH")
            if negotiated_version == 2:
                validate_v2_ephemeral(payload, expected_epoch=negotiated_epoch)
            if str(payload.get("type") or "").lower() == "readiness":
                # Session validation above remains authoritative. This probe must
                # never enter wx, read history, or renegotiate the session epoch.
                status, body = 200, {"ready": True}
                if reply_subject and self.durable_store is not None:
                    body.update(self.durable_store.paired_feed_high_water(pair_id=self.subjects.pair_id, domain="events"))
            else:
                # Scope attachment operations to the negotiated RPC installation and pair.
                payload = {key: value for key, value in payload.items() if key != "_attachment_source"}
                if "attachment_file_ids" in body_payload:
                    for key in ("attachment_file_ids", "attachment_revision", "client_send_id", "text", "model", "model_change_mode"):
                        if key in body_payload:
                            payload.setdefault(key, body_payload[key])
                if ("attachment_file_ids" in payload or "attachment_send_id" in payload
                        or "attachment_send_id" in body_payload):
                    payload["_attachment_source"] = (
                        (self.subjects.pair_id, device_id)
                        if self.chat_attachment_support and reply_subject and negotiated_version == 2 else None
                    )
                command_type = str(payload.get("type") or "").lower()
                if command_type in {"tool_settings_get", "tool_settings_set"} and (
                    not reply_subject or session_key not in self._tool_settings_sessions
                ):
                    raise ValueError("TOOL_SETTINGS_CAPABILITY_REQUIRED")
                agy_capable = session_key in self._agy_workspace_sessions
                if command_type in {"agy_configure", "new_chat"} and not agy_capable:
                    requested_model = str(payload.get("model") or body_payload.get("model") or "").strip().lower()
                    if command_type == "agy_configure" or requested_model in {AGY_MODEL_ID, "agy"}:
                        raise ValueError("AGY_WORKSPACE_CAPABILITY_REQUIRED")
                route = asyncio.to_thread(self._invoke_route_command, payload)
                if payload.get("type") in {"history_list", "history_read", "execution_page_v3", "content_page"}:
                    try:
                        status, body = await asyncio.wait_for(route, timeout=5.0)
                    except asyncio.TimeoutError:
                        status, body = 503, {"accepted": False, "error": "READ_DEADLINE_EXCEEDED"}
                else:
                    status, body = await route
                if command_type == "model_list" and not agy_capable and isinstance(body.get("models"), list):
                    body = {**body, "models": [item for item in body["models"]
                            if not isinstance(item, dict) or item.get("id") != AGY_MODEL_ID]}
            event = build_response_event(
                request_id=request_id,
                status=status,
                body=body,
                chat_id=chat_id,
            )
            if negotiated_version == 2:
                event.update({"protocol_version": 2, "epoch": negotiated_epoch,
                              "request_id": request_id, "chat_id": chat_id, "body": body})
        except Exception as exc:
            event = build_error_response(request_id, 500, str(exc) or "error")
            if negotiated_version == 2:
                event.update({"protocol_version": 2, "epoch": negotiated_epoch,
                              "request_id": request_id, "chat_id": chat_id,
                              "body": {"error": str(exc) or "error"}})
        await self._publish_response(event, reply_subject)

    def _prepare_notification_facts(self) -> None:
        self.durable_store.reconcile_notification_finals(self.subjects.pair_id)

    async def _publish_response(self, event: dict, reply_subject: str) -> None:
        if self.durable_store is not None:
            event = {**event, "notification_feed_id": self.durable_store.get_meta("notification_feed_id")}
        if reply_subject:
            # Core publish deliberately bypasses JetStream even for large pages.
            if self._nats_client is not None:
                encoded = encode_payload(event)
                if len(encoded) > 128 * 1024:
                    error = build_error_response(str(event.get("request_id") or ""), 413, "RESPONSE_BUDGET_EXCEEDED")
                    for field in ("protocol_version", "epoch", "chat_id", "notification_feed_id"):
                        if field in event:
                            error[field] = event[field]
                    encoded = encode_payload(error)
                await self._nats_client.publish(reply_subject, encoded)
            return
        await self.publish_event(event)

    async def publish_event(self, payload: dict[str, Any]) -> None:
        if self.jetstream is None:
            return

        event = dict(payload)
        if self.durable_store is not None:
            if "canonical_hash" in event:
                event = feed_bound_fact(event, pair_id=self.subjects.pair_id,
                    notification_feed_id=self.durable_store.get_meta("notification_feed_id"))
            else:
                event["notification_feed_id"] = self.durable_store.get_meta("notification_feed_id")
        event_type = str(event.get("type") or "event")
        if not event.get("event_id"):
            event["event_id"] = make_event_id(event_type)
        subject = self.subjects.files if event_type.startswith("file_") else self.subjects.events
        if self._nats_client is not None:
            live_subject = f"zgwd.{self.subjects.pair_id}.live-files" if event_type.startswith("file_") else self.subjects.hints
            await self._nats_client.publish(live_subject, encode_payload(event))
        else:
            await self.jetstream.publish(subject, encode_payload(event))

    def _start_outbox_workers(self) -> list[asyncio.Future]:
        if self._stop_requested or self.jetstream is None or self.durable_store is None:
            return []
        started = []
        for lane in ("notification", "other"):
            task = self._outbox_tasks.get(lane)
            if task is None or task.done():
                report = asyncio.get_running_loop().create_future()
                task = asyncio.create_task(self._outbox_worker(lane, report))
                self._outbox_tasks[lane] = task
                started.append(report)
        return started

    async def drain_outbox(self) -> int:
        """Await one bounded batch in each independent lane."""
        reports = self._start_outbox_workers()
        if not reports:
            return 0
        # Workers report their first batch while continuing backlog/retry in place.
        results = await asyncio.gather(*reports)
        return sum(results)

    async def _outbox_worker(self, lane: str, report: asyncio.Future) -> None:
        try:
            while not self._stop_requested:
                await self._maintain_outbox()
                async with self._outbox_locks[lane]:
                    count, retry, more = await self._drain_outbox_lane(lane)
                if not report.done():
                    report.set_result(count)
                if count:
                    self._outbox_delays[lane] = 0.25
                if not retry and not more:
                    return
                if retry:
                    await asyncio.sleep(self._outbox_delays[lane])
                    self._outbox_delays[lane] = min(30.0, self._outbox_delays[lane] * 2)
                else:
                    await asyncio.sleep(0)
        finally:
            if not report.done():
                report.set_result(0)

    async def _maintain_outbox(self) -> None:
        """Piggyback one bounded batch on existing workers, never on the GUI."""
        if os.environ.get("REMOTE_CONTROL_OUTBOX_RETENTION", "1").strip().lower() in {"0", "false", "off", "no"}:
            return
        now = time.monotonic()
        if now < self._outbox_maintenance_after:
            return
        self._outbox_maintenance_after = now + 300
        store = self.durable_store
        if not callable(getattr(store, "publication_domains", None)):
            return
        def batch():
            domains = store.publication_domains(pair_id=self.subjects.pair_id)
            if domains:
                domain = domains[self._outbox_maintenance_domain % len(domains)]
                self._outbox_maintenance_domain += 1
                store.retain_publication_outbox(pair_id=self.subjects.pair_id, domain=domain, dry_run=False)
        try:
            await asyncio.to_thread(batch)
        except Exception:
            # Maintenance cannot retire publication; retry on a later worker run.
            pass

    async def _drain_outbox_lane(self, lane: str) -> tuple[int, bool, bool]:
        published = 0
        owner_hints = {}
        try:
            rows = self.durable_store.pending_outbox(pair_id=self.subjects.pair_id, lane=lane)
            for row in rows:
                if self._stop_requested:
                    return published, False, False
                identity = dict(pair_id=row["pair_id"], domain=row["domain"])
                if row.get("terminal_notification"):
                    self.durable_store.mark_outbox_acked(
                        row["sync_sequence"], consumer_id=f"publisher:{row['pair_id']}", **identity)
                    continue
                if str(row.get("blocked_reason") or "").startswith("permanent:"):
                    return published, False, False
                raw = bytes(row["payload"])
                try:
                    envelope = validate_v2_durable(decode_payload(raw))
                    if row["subject_domain"] not in {"events", "files"}:
                        raise ValueError("INVALID_SUBJECT_DOMAIN")
                    if (envelope["event_id"] != row["event_id"] or
                            envelope["domain"] != row["domain"] or
                            envelope["sync_sequence"] != row["sync_sequence"]):
                        raise ValueError("OUTBOX_IDENTITY_MISMATCH")
                except (ValueError, TypeError, KeyError) as exc:
                    self.durable_store.record_outbox_failure(row["sync_sequence"], str(exc), permanent=True, **identity)
                    if lane == "other":
                        return published, False, False
                    continue
                subject = self.subjects.files if row["subject_domain"] == "files" else self.subjects.events
                try:
                    if self._nats_client is not None:
                        eligible = envelope["kind"] in NOTIFY_KINDS
                        if envelope["kind"] in {"assistant_final", "action_required", "failed"}:
                            try:
                                authority = self.durable_store.get_chat_read_state(envelope["chat_id"], pair_id=self.subjects.pair_id)
                                eligible = envelope["body"].get("generation") == authority["generation"]
                            except ValueError:
                                eligible = False
                        if eligible:
                            ack = await self.jetstream.publish(self.subjects.notifications,
                                encode_payload(compact_notification(envelope, pair_id=self.subjects.pair_id, notification_feed_id=self.durable_store.get_meta("notification_feed_id"))))
                        else:
                            ack = True
                        if envelope["kind"] == "execution_entry":
                            hint = {"notification_feed_id": self.durable_store.get_meta("notification_feed_id"), "type": "execution_changed", "chat_id": envelope["chat_id"],
                                    "revision": envelope["revision"], "sync_sequence": envelope["sync_sequence"]}
                            owner_hints[envelope["chat_id"]] = hint
                        elif envelope["kind"] in {"assistant_final", "user_message"}:
                            await self._nats_client.publish(self.subjects.hints, encode_payload({
                                "notification_feed_id": self.durable_store.get_meta("notification_feed_id"), "type": "history_changed", "chat_id": envelope["chat_id"],
                                "event_id": envelope["event_id"] + ":hint", "revision": envelope["revision"]}))
                        elif envelope["kind"] in {"state", "state_changed"}:
                            await self._nats_client.publish(f"zgwd.{self.subjects.pair_id}.owner-hints." + hashlib.sha256(envelope["chat_id"].encode()).hexdigest(), encode_payload({
                                "notification_feed_id": self.durable_store.get_meta("notification_feed_id"), "type": "state_hint", "chat_id": envelope["chat_id"],
                                "revision": envelope["revision"], "sync_sequence": envelope["sync_sequence"]}))
                        else:
                            await self._nats_client.publish(self.subjects.hints, encode_payload(feed_bound_fact(
                                envelope, pair_id=self.subjects.pair_id,
                                notification_feed_id=self.durable_store.get_meta("notification_feed_id"))))
                    else:
                        wire = feed_bound_fact(
                            envelope, pair_id=self.subjects.pair_id,
                            notification_feed_id=self.durable_store.get_meta("notification_feed_id"))
                        withdrawn = getattr(self.durable_store, "execution_fact_is_withdrawn", None)
                        if envelope["kind"] == "execution_entry" and withdrawn and withdrawn(envelope["event_id"]):
                            wire["body"] = {"kind": "info", "title": "内容已撤回", "withdrawn": True,
                                            "canonical_item_id": envelope["body"].get("canonical_item_id")}
                            wire["canonical_hash"] = canonical_durable_hash(wire)
                        ack = await self.jetstream.publish(subject, encode_payload(wire))
                    if ack is None and type(self.jetstream).__module__.startswith("nats"):
                        raise RuntimeError("missing_publish_ack")
                    self.durable_store.mark_outbox_acked(row["sync_sequence"], consumer_id=f"publisher:{row['pair_id']}", **identity)
                    published += 1
                except Exception as exc:
                    self.durable_store.record_outbox_failure(row["sync_sequence"], str(exc), **identity)
                    return published, True, False
            for owner, hint in owner_hints.items():
                subject = f"zgwd.{self.subjects.pair_id}.owner-hints." + hashlib.sha256(owner.encode()).hexdigest()
                await self._nats_client.publish(subject, encode_payload(hint))
            return published, False, published > 0 or len(rows) == 100
        except Exception:
            # A lane-local store failure must not cancel the other worker.
            return published, True, False

    def repair_outbox_row(self, sync_sequence: int) -> None:
        if self.durable_store is None:
            return
        with self.durable_store._connect() as conn:
            conn.execute("UPDATE publication_outbox SET attempts=0,blocked_reason=NULL WHERE pair_id=? AND sync_sequence=?", (self.subjects.pair_id,int(sync_sequence)))

    def stop(self) -> None:
        self._stop_requested = True
        loop = self._loop
        if loop is not None and loop.is_running():
            try:
                future = asyncio.run_coroutine_threadsafe(self._close_async(), loop)
                future.result(timeout=5)
            except Exception:
                pass
            loop.call_soon_threadsafe(loop.stop)
        thread = self._thread
        if thread and thread.is_alive():
            thread.join(timeout=5)
        self._thread = None

    async def _close_async(self) -> None:
        self._stop_requested = True
        tasks = list(self._outbox_tasks.values())
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._outbox_tasks.clear()
        if self._rpc_subscription is not None:
            with contextlib.suppress(Exception):
                await self._rpc_subscription.unsubscribe()
            self._rpc_subscription = None
        subscription = self._command_subscription
        self._command_subscription = None
        if subscription is not None:
            close = getattr(subscription, "unsubscribe", None) or getattr(subscription, "drain", None)
            if callable(close):
                result = close()
                if asyncio.iscoroutine(result):
                    with contextlib.suppress(Exception):
                        await result
        client = self._nats_client
        self._nats_client = None
        if client is not None:
            close = getattr(client, "drain", None) or getattr(client, "close", None)
            if callable(close):
                result = close()
                if asyncio.iscoroutine(result):
                    with contextlib.suppress(Exception):
                        await result

    def set_event_loop(self, loop: asyncio.AbstractEventLoop | None) -> None:
        self._loop = loop

    def publish_event_threadsafe(self, payload: dict[str, Any]) -> bool:
        loop = self._loop
        if loop is not None:
            try:
                if loop.is_running():
                    coro = self.publish_event(payload)
                    try:
                        asyncio.run_coroutine_threadsafe(coro, loop)
                    except Exception:
                        coro.close()
                        return False
                    return True
            except Exception:
                return False

        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            return False
        try:
            if running_loop.is_running():
                running_loop.create_task(self.publish_event(payload))
                return True
        except Exception:
            return False
        return False

    def _route_command(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        command_type = str(payload.get("type") or "").strip().lower()
        if command_type in {"content_page", "chat_read_state", "mark_chat_read", "execution_tail",
                            "execution_history", "execution_snapshot", "execution_backfill"}:
            body = payload.get("body") if isinstance(payload.get("body"), dict) else {}
            owner = str(payload.get("chat_id") or body.get("chat_id") or "").strip()
            is_terminal_history = getattr(self.durable_store, "is_terminal_history_chat", None)
            if owner and is_terminal_history and is_terminal_history(owner):
                return 404, {"accepted": False, "error": "chat_not_found"}
        if command_type == "content_page" and self.durable_store is not None:
            body = payload.get("body") if isinstance(payload.get("body"), dict) else {}
            try:
                return 200, self.durable_store.read_content_page(chat_id=str(payload.get("chat_id") or ""),
                    cursor=str(body.get("cursor") or ""), secret=self.token)
            except (ValueError, TypeError) as exc:
                return 409, {"error": str(exc)}
        if command_type in {"notification_sync", "notification_sync_complete", "read_state_sync"}:
            if self.durable_store is None:
                return 503, {"error": "notification_authority_unavailable"}
            body = payload.get("body") if isinstance(payload.get("body"), dict) else {}
            try:
                if command_type == "read_state_sync":
                    snapshot = self.durable_store.notification_sync(pair_id=self.subjects.pair_id,
                        device_id=str(payload.get("device_id") or "") + ":read-authority",
                        incarnation=self.notification_incarnation, baseline=0, secret=self.token,
                        cursor=str(body.get("cursor") or ""), read_only=True)
                    return 200, {"accepted": True, "partial": not snapshot["done"],
                        "has_more": not snapshot["done"], "next_cursor": snapshot["cursor"],
                        "chats": [{"chat_id": state["chat_id"], "read_state": state} for state in snapshot["records"]]}
                scope = dict(pair_id=self.subjects.pair_id, device_id=str(payload.get("device_id") or ""),
                             incarnation=str(body.get("incarnation") or ""), secret=self.token,
                             notification_feed_id=str(body.get("notification_feed_id") or ""))
                if scope["incarnation"] != self.notification_incarnation:
                    raise ValueError("STALE_NOTIFICATION_INCARNATION")
                if command_type == "notification_sync_complete":
                    return 200, {"processed_sequence": self.durable_store.complete_notification_sync(
                        **scope, completion_token=str(body.get("completion_token") or ""))}
                return 200, self.durable_store.notification_sync(**scope, baseline=body.get("baseline", 0),
                    cursor=str(body.get("cursor") or ""), limit=body.get("limit", 100))
            except (ValueError, TypeError) as exc:
                return 409, {"error": str(exc)}
        if command_type in {"mark_chat_read", "chat_read_state"}:
            if self.durable_store is None:
                return 503, {"error": "read_authority_unavailable"}
            body = payload.get("body") if isinstance(payload.get("body"), dict) else payload
            owner = str(payload.get("chat_id") or body.get("chat_id") or "")
            try:
                if command_type == "chat_read_state":
                    state = self.durable_store.get_chat_read_state(owner, pair_id=self.subjects.pair_id)
                else:
                    if "notification_feed_id" in body and body["notification_feed_id"] != self.durable_store.get_meta("notification_feed_id"):
                        raise ValueError("STALE_NOTIFICATION_FEED")
                    state = self.durable_store.mark_chat_read(pair_id=self.subjects.pair_id, chat_id=owner,
                        generation=body.get("generation"), message_id=body.get("message_id"),
                        answer_seq=body.get("answer_seq"), operation_id=body.get("operation_id"))
                    if callable(self.on_chat_read_changed):
                        self.on_chat_read_changed(state)
                return 200, {"accepted": True, "read_state": state}
            except (ValueError, TypeError) as exc:
                return 409, {"accepted": False, "error": str(exc)}
        if command_type == "chat_information" and callable(self.on_chat_information):
            return self.on_chat_information(payload)
        if command_type == "execution_page_v3" and callable(self.on_execution_page):
            return self.on_execution_page(payload)
        if command_type in {"execution_tail", "execution_history", "execution_snapshot"}:
            if self.durable_store is None:
                return 503, {"error": "execution_authority_unavailable"}
            body = payload.get("body") if isinstance(payload.get("body"), dict) else payload
            try:
                return 200, self.durable_store.load_execution_page(
                    pair_id=self.subjects.pair_id,
                    domain=str(body.get("sequence_domain") or "events"),
                    chat_id=str(payload.get("chat_id") or body.get("chat_id") or ""),
                    secret=self.token,
                    limit=int(body.get("limit") or 100),
                    cursor="" if command_type in {"execution_tail", "execution_snapshot"} else str(body.get("cursor") or ""),
                )
            except (TypeError, ValueError) as exc:
                return 409, {"error": str(exc), "recovery": "SNAPSHOT_REQUIRED"}
        if command_type == "execution_backfill":
            if self.durable_store is None:
                return 503, {"error": "execution_authority_unavailable"}
            body = payload.get("body") if isinstance(payload.get("body"), dict) else payload
            try:
                return 200, self.durable_store.load_execution_range(
                    pair_id=self.subjects.pair_id,
                    domain=str(body.get("sequence_domain") or "events"),
                    chat_id=str(payload.get("chat_id") or body.get("chat_id") or ""),
                    revision=int(body.get("revision")),
                    start_sequence=int(body.get("from_sequence") or 0),
                    end_sequence=int(body.get("to_sequence") or 0),
                )
            except (TypeError, ValueError) as exc:
                return 409, {"error": str(exc), "recovery": "SNAPSHOT_REQUIRED"}
        if command_type == "message" and callable(self.on_message):
            return self.on_message(payload)
        if command_type == "new_chat" and callable(self.on_new_chat):
            return self.on_new_chat(payload)
        if command_type == "reply_request" and callable(self.on_reply_request):
            return self.on_reply_request(payload)
        if command_type == "state" and callable(self.on_state):
            return self.on_state(payload)
        if command_type in {"tool_settings_get", "tool_settings_set"}:
            callback = self.on_tool_settings_get if command_type == "tool_settings_get" else self.on_tool_settings_set
            if callable(callback):
                body = payload.get("body") if isinstance(payload.get("body"), dict) else {}
                return callback({**body, **payload})
        if command_type == "agy_configure" and callable(self.on_agy_configure):
            body = payload.get("body") if isinstance(payload.get("body"), dict) else {}
            return self.on_agy_configure({**body, **payload})
        if command_type == "model_list" and callable(self.on_model_list):
            return self.on_model_list()
        if command_type == "common_commands_list" and callable(self.on_common_commands_list):
            return self.on_common_commands_list()
        if command_type == "common_commands_create" and callable(self.on_common_commands_create):
            return self.on_common_commands_create(payload)
        if command_type == "common_commands_update" and callable(self.on_common_commands_update):
            return self.on_common_commands_update(payload)
        if command_type == "common_commands_delete" and callable(self.on_common_commands_delete):
            return self.on_common_commands_delete(payload)
        if command_type == "common_commands_pin" and callable(self.on_common_commands_pin):
            return self.on_common_commands_pin(payload)
        if command_type == "common_commands_unpin" and callable(self.on_common_commands_unpin):
            return self.on_common_commands_unpin(payload)
        if command_type == "common_commands_move_up" and callable(self.on_common_commands_move_up):
            return self.on_common_commands_move_up(payload)
        if command_type == "common_commands_move_down" and callable(self.on_common_commands_move_down):
            return self.on_common_commands_move_down(payload)
        if command_type == "rename_chat" and callable(self.on_rename_chat):
            return self.on_rename_chat(payload)
        if command_type in {"hide_history_chat", "native_delete_target", "delete_native_session"} and callable(self.on_history_mutation):
            return self.on_history_mutation(payload)
        if command_type == "update_settings" and callable(self.on_update_settings):
            return self.on_update_settings(payload)
        if command_type == "speed_options" and callable(self.on_speed_options):
            return self.on_speed_options(payload)
        if command_type == "set_speed" and callable(self.on_set_speed):
            return self.on_set_speed(payload)
        if command_type == "clear_context" and callable(self.on_clear_context):
            return self.on_clear_context(payload)
        if command_type == "history_list" and callable(self.on_history_page):
            body = payload.get("body") if isinstance(payload.get("body"), dict) else payload
            return self.on_history_page(body)
        if command_type == "history_list" and callable(self.on_history_list):
            return self.on_history_list()
        if command_type == "history_read" and callable(self.on_history_read):
            return self.on_history_read(payload)
        if command_type == "notes_changes" and callable(self.on_notes_changes):
            return self.on_notes_changes(payload)
        if command_type == "notes_bulk_docs" and callable(self.on_notes_bulk_docs):
            return self.on_notes_bulk_docs(payload)
        if command_type in FILE_EVENT_TYPES and callable(self.on_file_command):
            return self.on_file_command(payload)
        return 404, {"accepted": False, "error": "unknown_type"}

    def _invoke_route_command(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        if payload.get("type") in {"notification_sync", "notification_sync_complete", "read_state_sync", "content_page"}:
            return self._route_command(payload)
        if self._invoke_callback is None:
            return self._route_command(payload)
        return self._invoke_callback(lambda: self._route_command(payload))
