# Remote slimming protocol and controlled tunnel deployment

This is a coordinated protocol upgrade. Source verification does not update the daily MC process, physical phone, or public endpoint. Do not restart the daily MC, clear histories or notification ledgers, drain old consumers, or alter OneDrive data.

## Channels and permissions

Clients use `zgwd.<pair>.rpc`. Reply subjects bind pair, device, session and request through SHA-256 segments. Subscribe and await PONG before publishing. The server validates the exact reply subject and negotiated epoch. Timeouts cancel subscriptions; uncertain business writes are not automatically resent.

Foreground hints and live files use uncaptured Core subjects. Execution hints identify owners and revisions. Visible execution pages fetch the latest 50 rows; older rows require explicit paging. Recent chat pages contain 30 summaries and initial histories contain 10 turns. Partial pages merge without deleting omitted owners. Long content has explicit owner/revision-bound continuations. Partial answers cannot acknowledge the complete answer as read.

The server owns `ZGWD_NOTIFY_<pair>` with limits of seven days, 32 MiB and 20,000 messages, and reads the limits back after updating. Compact projections preserve stable identities and carry their own hash. Canonical facts and full content remain in SQLite. Android pulls 50 records per batch with at most 100 pending acknowledgements. ACK does not mean read.

Execution detail delivery applies withdrawal at read or publish time. A page or replay that needs a retired fact may require a fresh snapshot through `SNAPSHOT_REQUIRED`. A JetStream-only fallback publishes a content-free withdrawal projection with its own wire hash and the original fact hash, identity and sequence. The canonical fact and ordered publication acknowledgement remain in storage. The current source verification used local SQLite and an offline transport capture.

Production uses separate `mc` and `mobile` users. The mobile password is the pairing token; the desktop password is independently generated in application data. Mobile permissions allow scoped RPC, notification consumption and ACK, but deny stream mutation and legacy mixed-stream access. Legacy token-only clients require a coordinated upgrade.

## Usage and final answers

State and history detail snapshots can carry `session_usage` with `stamp`, `revision`, `supported` and `tokens`. The feed-scoped `chat_session_usage` hint sends the same structure when the owner’s usage changes. `tokens: null` means unknown and `0` is a measured zero. Older payloads may omit `session_usage`. The `chat_information` command returns `detail_rows` in desktop order plus optional `session_total_tokens`. Codex and Kimi return six detail rows. AGY returns eight detail rows. All three keep the legacy four-row `rows` projection. `chat_information_changed` refreshes the open view through the existing subscription, while `chat_session_usage` updates the chat header. A clear retires prior usage by chat revision, and AGY quota callbacks must match the current provider account.

`execution_page_v3` marks completed public answers as `kind: final` and sends `message_id` when the canonical assistant identity is available. The identity map participates in freezing the snapshot. `answer_text` preserves original Markdown and can carry `answer_text_continuation` for the owner-bound `content_page` command, including completed legacy answers without a canonical ID. Typed `answer_preview` rows represent partial or unconfirmed answers.

## Pending tool settings

A negotiated V2 peer advertising `tool-settings-v1` accepts `tool_settings_get` and `tool_settings_set` for a selected chat. Requests and responses are scoped to the current computer and chat. GET returns the tool, options and effective settings. SET merges the supplied `settings` fields and returns the effective selection. MC validates fields against the desktop catalog and stores the pending selection separately from desktop tool defaults and already accepted turns. Compatible older peers retain their existing controls.

New chats initiated on either client inherit the selected desktop’s tool defaults. An unchanged effective Codex selection allows a follow-up in the active turn. A change queues an independent turn. When a cold legacy catalog is needed before an independent launch, MC can reject without accepting the send; RC retains the draft and attachment references and permits a later retry.

## Chat attachments

A negotiated V2 peer advertises `chat-attachments-v1` when the managed HTTP receiver is available. The pair, chat and send ID bind four stages. RC requests upload preparation with `file_upload_request`, uploads complete bytes over HTTP PUT, confirms with `file_complete` and submits a single chat message with `attachment_file_ids` and `client_send_id`. The current server accepts an empty instruction when valid attachment IDs are present. MC derives source authority from the negotiated RPC and validates the references against source, chat and clear revision. PUT publishes complete bytes atomically. SQLite binds the receipt to the original payload and owner. A retry after acknowledgement loss uses the original frozen payload and send ID. A send whose acceptance could not be confirmed after an MC exit stays pending. RC retains the option to save the draft locally.

For a desktop file offer, channel preparation may run in the background. The desktop library protects the file during local publication submission. A remote `file_delete` during that interval returns 409 with `file_offer_publication_in_progress` and `retryable: true`. Local submission does not confirm broker delivery.

## Chat collection pagination

Chat collection cursors bind the current chat excluded from the first page's SQLite rows. Continuations reuse that exclusion if the desktop changes chats. Cursors that lack it receive the 409 `REFRESH_COLLECTION` recovery response and require a fresh first page.

## Recovery and migration

Capable peers negotiate `notification-feed-v1` and the database UUID `notification_feed_id`. Baselines and recovery checkpoints are scoped to pair/feed/domain/connection scope. A changed database UUID establishes a new authority baseline without clearing canonical posted/terminal/read deduplication. Broker incarnation changes only paging; a lower sequence on the same feed never proves replacement. A restored backup with the same UUID cannot be identified automatically. Previously terminal events do not become new notifications after upgrade. See [the current deployment](handoff.md) for installed evidence and remaining acceptance.

Android retains its installation baseline and posted ledger. It establishes current read/delete authority, then processes authoritative notification snapshots through the existing actor and ledger before pulling the new live consumer. Deliver-new is only an overlap mechanism; it does not replace offline recovery.

SQLite snapshots bind installation, pair, stream incarnation and business high-water H. Pages contain at most 100 metadata records and stay within the response budget. Background recovery throttles pages. Canonical final/outbox gaps are reconciled, and clear/delete authority suppresses stale generations. Each page persists migration phase and cursor. Only an explicit receipt after all records are processed advances the device checkpoint. Device processing and shared read cursors remain separate.

MC uses the canonical chat owner to suppress visible terminal-only notifications at creation, reconciliation, snapshot materialization and queued publication. MC-created chats remain eligible when linked to a native session. Read, clear and delete control facts retain their usual delivery. Snapshot schema initialization marks pre-upgrade snapshots as unfiltered. Their cursors and completion receipts cannot advance the device checkpoint. Filtered snapshots advertise `covers_notification_replay` and retain H across omitted facts. After completing such a snapshot, paired RC acknowledges matching compact visible notifications through H while processing later notifications and control facts normally.

A stream rebuild changes incarnation and invalidates old continuations. Recovery restarts against authoritative state while preserving installation baseline and deduplication identity. Rollback must retain the new protocol and ledgers; restoring an old APK that reads legacy sequence one is unsupported.

## Tunnel ownership and diagnostics

`REMOTE_CONTROL_CLOUDFLARED_PROTOCOL` accepts auto, quic or http2. An optional `REMOTE_CONTROL_CLOUDFLARED_COMMAND` supplies a validated named-tunnel argv, executed without a shell. Never expose tokens or full command lines in shared diagnostics. An operating-system lease binds managed ownership to pair and tunnel identity. Stop only owned process handles; never kill all processes by image name.

Existing Windows services are managed only with explicit `REMOTE_CONTROL_CLOUDFLARED_OWNER_MODE=service`. Health distinguishes origin, DNS/TCP route, connector channels and public readiness. Restart requires healthy origin/network and confirmed zero owned channels for 60 seconds, with at most two attempts per ten minutes. Unknown channel state does not authorize restart. TCP reachability does not prove UDP health, and HTTP/2 cannot repair DNS.

Before deployment record cloudflared version, redacted startup source, origin, broker server_id and APK hashes. Compare QUIC and HTTP/2 on the same version/network for at least 15 minutes and 30 lightweight requests each. `scripts/diagnose_tunnel_path.py` probes only explicitly supplied addresses and does not modify services, proxy settings or production connectors. Change one variable at a time and distinguish DNS, UDP 7844, TCP 7844 and HTTP/WebSocket failures.

The user restarts daily MC. Then verify capabilities/server_id and use the existing data-preserving ARM64 physical-phone upgrade script. Public list p95, 20 controlled disconnects, an 8-12 hour soak, and physical TalkBack/lock-screen checks require separate deployment evidence. Isolated broker byte measurements and emulator tests do not substitute for those checks.

Token-file leases read only the explicitly supplied file internally and derive identity from the Cloudflare token tunnel UUID. Inline, equals-form, slash-format and copied-file representations of the same token share ownership. Secret rotation retains the lease when the tunnel UUID is unchanged. Credentials JSON uses TunnelID. Opaque tokens without a decodable tunnel UUID use a token digest; opaque-token rotation changes identity because continuity cannot be established. Credential contents and raw paths are excluded from failure diagnostics. Missing/unreadable credentials fail startup safely.

## Publication history maintenance (2026-10-24 source)

SQLite publication progress is durable per pair/domain. It records broker acknowledgement or the deliberate omission of a terminal-only notification. Phone consumption and read acknowledgement have separate cursors. Published outbox copies older than seven days may be removed only at/below that confirmed prefix, in one default-500 (maximum-1000) batch. Durable facts, authoritative notification recovery, user history and device cursors remain available. Existing outbox workers check before publication batches while active and run at most one background maintenance batch per five minutes; no worker activity means no cleanup; `REMOTE_CONTROL_OUTBOX_RETENTION=0` disables this maintenance. Busy writes yield rather than blocking the GUI. No physical database compaction is performed.

The existing notification stream remains bounded to seven days, 32 MiB and 20,000 messages, with limits checked after initialization. Legacy COMMAND/EVENT stream expiration remains disabled: the existing current-client snapshot recovery contract does not establish authoritative offline recovery for every legacy client. The no-client legacy publication fallback remains intact. No legacy retention compatibility claim is made by the current isolated tests.


## Database feed identity and recovery (2026-10-24 source)

`notification-feed-v1` advertises the persistent SQLite `meta.notification_feed_id` as `notification_feed_id` in hello/readiness. It survives reconnect, cleanup, restart and broker replacement. `notification_incarnation` identifies the broker stream only: changing it invalidates a snapshot cursor, not the established database baseline. A newly created database gets a distinct UUID. Lower numeric watermarks alone never establish a reset.

Feed-aware notification recovery keeps a separate device baseline/checkpoint per pair, installation and feed, leaving legacy progress and immutable canonical facts intact. Signed snapshot cursors and completion receipts select a snapshot bound to that same feed and stream; retired-feed requests are rejected. All durable transport deliveries, including full canonical fallback facts, bind the feed in a separately hashed projection with fact_hash retaining the original canonical hash. Old stored durable facts keep their original hash. The client establishes a fresh authoritative hello baseline once per feed, excludes older finals, then recovers new finals normally. Posted/read ledgers and pending read acknowledgements remain intact.

The feed field is optional for legacy clients and servers. Without the capability, legacy behavior remains and a database replacement cannot be inferred safely; upgrade both endpoints for feed-reset recovery. Restoring an older backup containing the same UUID cannot be detected automatically; this implementation provides no automatic restore/rotation boundary. Treat such a restore as an operator-managed database replacement with a fresh database identity before enabling recovery; never rotate merely because the high watermark decreased.

Verification uses isolated checkouts and temporary fake-builder targets. No daily MC restart, real package update or personal-device installation is part of this repair. Foreground service/store regression reproduces a retained high revision rejecting a fresh lower revision after feed replacement; that fixture does not prove the production foreground report has the same cause. Actual foreground and notification-shade acceptance remains post-deployment validation.

`mark_chat_read` may include `body.notification_feed_id`; an explicit identity must match the current database feed before any read mutation. An absent field retains legacy compatibility. Current native pending read targets retain their feed through this request boundary.
