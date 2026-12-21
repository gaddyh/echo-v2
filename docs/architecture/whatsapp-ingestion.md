# WhatsApp Ingestion — Architecture

Read this document when working on: message ingestion from any WhatsApp
provider, the Baileys connector integration, `event_inbox` consumption,
WAHA batch ingestion, the WAHA message consumer, WAHA media decryption,
WAHA session management, QR onboarding, or the UpCloud agent protocol.

Provider map (three ingestion paths):

- **Baileys** (via the separate `echo-whatsapp-connector` Node service) —
  production receive path; see also `BAILEYS_INCIDENT_COOKBOOK.md` for
  connector incident operations.
- **WAHA** (GOWS batch agents on UpCloud VMs) — receive-only path described
  below; agent-side contract in `docs/upcloud-waha-agent-prompt.md` and
  `docs/waha-agent-account-identity.md`.
- **Green API / 360dialog** — legacy/bot-side paths (360dialog remains the
  outbound bot channel).

## Baileys `event_inbox` consumption contract

- Echo owns marking `whatsapp_connector.event_inbox.processed_at` when it
  finishes consuming an event — both consumers: messages via
  `complete_claimed_event`, connection-state via `process_claimed_event`
  (including the stale-`state_version` ignore path). Marking runs in the
  same transaction as the ledger update and is idempotent
  (`processed_at IS NULL` guard). Failed events stay unprocessed so they
  remain retryable.
- The claim partial index is typed:
  `(event_type, received_at, id) WHERE processed_at IS NULL`
  (connector migration `008_event_inbox_typed_index`). Unmarked transport
  rows made every claim poll scan the 30-day never-consumed backlog — that
  was the 2026-11 Render "95ms × 3.6M SELECTs on event_inbox" finding.
- `scripts/backfill_event_inbox_processed.py` backfills `processed_at` from
  the ledger for already-consumed events (dry-run default, `--yes` to
  execute, batched). Run it once after enabling the state-event marking.

## WAHA batch ingestion (Phase 1)

- Two internal endpoints, shared-secret bearer auth (`WAHA_AGENT_TOKEN`,
  constant-time compare; unset → 503, fail closed):
  `POST /internal/waha/batch` and `POST /internal/waha/register`.
- `waha_event_inbox` is Echo's durable inbox for WAHA GOWS batch agents.
  Dedup key: `(session, message_id)` DB-unique. `data` is the exact raw
  Whatsmeow JSON string (never re-serialized); `sha256` is the agent's
  digest of its UTF-8 bytes and is validated before persisting.
- Whole batch = one transaction (`SET LOCAL synchronous_commit = on`).
  ACK is returned only after the commit returns; DB failure → 503, no ack.
- Same key + same hash → duplicate (no state reset, included in ACK).
  Same key + different hash → payload overwritten, `revision + 1`, status
  reset to `pending`. Within one batch the last occurrence of a key wins;
  discarded in-batch revisions are never ACKed.
- Revision semantics are last-writer-wins: the protocol has no globally
  monotonic revision ID, so a stale retry can overwrite a newer revision
  (accepted Phase 1 limitation; revisit before enabling downstream
  processing). `mark_processed(session, message_id, revision=…)` is
  revision-guarded so processing of an older revision can never mark a
  newer one processed.
- `waha_workers` is the registry/heartbeat table (idempotent upsert on
  `worker_id`, `first_registered_at` preserved). Availability is derived at
  read time from Echo-side `last_seen_at` + `health == 'ok'`
  (`WAHA_WORKER_HEARTBEAT_TIMEOUT_SECONDS`, default 90); worker-reported
  `last_heartbeat` is stored but never authoritative. Capacity eligibility
  (`active < max`) is kept separate from availability.
- Phase 1 has no consumer/normalizer: unassigned canary sessions are
  persisted only, no analysis dispatch, no media transfer. An ACK confirms
  durable receipt of the raw payload ONLY.
- `batch_id` is stored per row for tracing but is NOT unique and must never
  be used as a dedup key. The `bytes` request field is informational only.

## WAHA Phase 2 — message consumer + CDN-direct media (Nov 2026)

- `WahaMessageConsumer` (`services/waha_message_consumer.py`, env
  `WAHA_MESSAGE_CONSUMER_ENABLED`, default false) claims pending inbox rows
  (`claim_pending`: pending/failed/expired-lease, attempt-capped,
  `FOR UPDATE SKIP LOCKED`), parses the GOWS envelope
  (`services/waha_messages.py` — GOWS JSON never escapes the adapter) and
  routes it through `ChatIngestionService` exactly like the Baileys
  consumer. Completion is revision-guarded (`complete_claimed`).
- Session→user mapping: `whatsapp_connections` row with
  `provider='waha'`, `provider_connection_id=<session>`, empty credentials
  (Echo never calls WAHA). Link with
  `scripts/link_waha_session.py --session <name> --user-phone <phone>`;
  one waha connection per user (DB constraint).
- Media is CDN-direct: the envelope's `URL` serves *ciphertext*; Echo
  decrypts itself (`services/waha_media.py`, port of the verified
  `decrypt_media.py`): bounded HTTPS download → HKDF-SHA256(mediaKey,
  info="WhatsApp <Type> Keys", 112) → AES-256-CBC (no pad) → truncate to
  `fileLength` → verify SHA-256(plaintext) == `fileSHA256` (the trailing
  10-byte MAC scheme is skipped — the plaintext hash is the integrity
  gate). `WahaMediaUrlResolver` hands the plaintext to the enrichment
  pipeline as a `file://` temp path (content-addressed, age-cleaned,
  never persisted — user decision). `download_file` / `download_media`
  accept `file://` from Echo's own resolvers only.
- Transcription/enrichment run in the standard analysis workers — same
  path as Baileys (Modal Whisper must be configured).
- Backlog alerting: the consumer warns when unprocessed rows age past
  `WAHA_BACKLOG_ALERT_SECONDS` (default 1h) — media CDN URLs expire
  (~hours) and the agent deletes local rows after ACK, so there is no
  re-fetch fallback after expiry.
- Known limitation (same as Baileys): `messages` dedups on
  `(connection_id, provider_message_id)`, so only the *first* revision of
  an edited WAHA message is persisted; the inbox keeps every revision.
- GOWS gotcha: int64 fields serialize as JSON **strings** (`"fileLength":
  "7023"`) — the parser coerces digit-strings to int; non-numeric values
  make the media unavailable (terminal, not retried).
- Verified live (Nov 26 canary): 16 rows consumed, voice notes
  CDN-downloaded → HKDF/AES-decrypted → Modal Whisper-transcribed, byte-
  identical to the Baileys connector's transcriptions of the same notes.

## WAHA Phase 3 — session management + QR onboarding (agent-based)

Architectural invariant: **all communication across the Echo/worker
boundary is initiated by the worker agent over outbound HTTPS; WAHA
itself is never publicly accessible** (it stays on 127.0.0.1:3000). Echo
is the control plane (placement decisions, state, commands); the per-VM
agent is the execution layer (local WAHA REST API). Echo holds no WAHA
credentials.

- WAHA is a **receive-only** connector: no WhatsApp message sending through
  it, ever (intentional exclusion). Bot notifications use the independent
  360dialog infrastructure.
- `waha_sessions` (migration `0065`, + `last_qr_image`): one row per user
  (`UNIQUE(user_id)`) with a **stable** session name (`echo-<uuid>`,
  generated only at initial allocation — never the phone number) pinned to
  one registered worker. Lifecycle state is persisted independently of the
  `whatsapp_connections` row, so agent events can arrive before the create
  command completes; `reconcile_connection` backfills the connection row on
  save (WORKING-arrived-early still completes onboarding).
- `waha_commands` (migration `0066`): a PG-backed queue of management
  commands the agent claims by polling — `FOR UPDATE SKIP LOCKED`,
  lease-bounded (expired leases reclaim), attempt-capped (`failed`),
  idempotent completion. `allocate_and_enqueue_create` is atomic (advisory
  lock → get-or-create assignment → enqueue `create_and_start`): an
  assignment can never exist without an executable provisioning command,
  and retries reuse the same worker + session. Allocation eligibility:
  fresh heartbeat, `health=ok`, `management_protocol >= 1` (batch-only
  agents are never assigned), Echo-assigned count < `max_sessions`;
  lowest ratio, `worker_id` tie-break.
- **Per-worker management tokens**: issued once at a worker's first
  registration declaring `management_protocol >= 1` (returned once in the
  registration response; only the SHA-256 of the secret is stored).
  `POST /internal/waha/commands` and `POST /internal/waha/events` require
  `Authorization: Bearer wt_<worker_id>_<secret>` (constant-time). A worker
  sees only its own commands, reports only its own command results, and
  publishes events only for sessions assigned to it (403 otherwise). The
  batch/register endpoints keep the fleet token (`WAHA_AGENT_TOKEN`).
- **`POST /internal/waha/commands`** (agent poll, ~2 s, independent of the
  batch loop): claims lease-bounded commands for the authenticated worker;
  claiming never removes anything.
- **`POST /internal/waha/events`** (agent reporting; 200 only after state
  persisted / processing completed, 503 on temporary effect failure so the
  agent's bounded retries re-drive it idempotently):
  - `command_result` — `{event_id, worker_id, session, type,
    command_id, success, error?, qr?, status?, timestamp}` — completes the
    command (worker-guarded, idempotent); an optional `qr` payload
    (`get_qr`) or `status` payload (`get_status`) re-enters the state
    machine.
  - `session_status` — `{event_id, worker_id, session, type, status,
    failure?, timestamp}` — a WAHA `session.status` transition observed by
    the agent's local webhook listener. FAILED statuses may carry a
    `failure` object (agent 0.7+): the original whatsmeow error the agent
    preserved from the webhook's `payload.data.reason` (`event` name,
    reason `code`, TemporaryBan `expire_seconds`, server `message`; the
    raw XML node is dropped). See "Failure classification" below.
  - `qr_ready` — `{event_id, worker_id, session, type, status, qr:
    {mimetype, data}, timestamp}` — a pairing QR the agent fetched from
    its local WAHA. `timestamp` is epoch seconds; it orders events (the
    fence ignores older ones; byte-identical QR images are not re-sent).
- Status mapping: STARTING→connecting, SCAN_QR_CODE→pairing_required,
  WORKING→connected (+onboarding confirm); without classification
  STOPPED/FAILED→pairing_required (+disconnect notify); unknown statuses
  are logged and ignored (never regress an established connection). With
  classification enabled (see "WAHA session failure classification"), a
  classified FAILED maps by category (blocked / suspended / degraded /
  pairing_required) and STOPPED maps to degraded — never
  pairing_required, never a parent notification. Retry-safe side
  effects: `waha_sessions.pending_effect` keeps a transition's effect
  queued until it completes — a failed confirmation/QR delivery is
  retried on the next event while the state stays committed.

## WAHA session failure classification

The failure category is a **separate dimension from the lifecycle
status** (a FAILED session can be an infrastructure upgrade problem, a
parental re-pair problem, or an investigation item; `STOPPED` alone
never means re-pairing). Gated by `WAHA_FAILURE_CLASSIFICATION_ENABLED`
(default false — zero behavior change; enable only after every worker
runs agent >= 0.7, which is when `failure` objects start being
reported).

Verified against the deployed stack (WAHA 2026.10.1 GOWS, whatsmeow fork
@49d95f13bf4a — `connectionevents.go`; the agent's webhook path and the
FAILED-without-reason QR-timeout case verified live 2026-12-21):

- **SELF_RECOVERABLE** — EOF, connection reset, stream error 503,
  keepalive timeouts: whatsmeow auto-reconnects (`EnableAutoReconnect`
  default true) and these never produce a FAILED status at all
  (STARTING→WORKING only). No failure record, no parent notification, no
  competing restart mechanism. Downtime surfaces as connecting-state
  sessions in the Operations Center; a session connecting longer than
  `WAHA_CONNECTING_STALE_SECONDS` (default 600) is flagged stale.
- **UPGRADE_REQUIRED** — `ClientOutdated` (connect failure 405): the
  server rejected this client build; re-pairing cannot help. Ops Center
  correlates failures across workers (the failure rows carry worker +
  agent version).
- **REPAIR_REQUIRED** — `LoggedOut` (reasons 401/403/406): the only
  failure with verified evidence that the credentials are unusable —
  whatsmeow **deletes the session store** on it. Triggers the existing
  parent reconnection workflow (`notify_disconnected` effect; duplicate
  notifications prevented by the pending-effect queue).
- **OTHER_FAILURE** — `TemporaryBan` (402; credentials intact, expiry
  preserved, no auto-reconnect until a restart), `ConnectFailure`
  (unmapped codes 400/409/415/418/501), `CATRefreshError`,
  `StreamReplaced` (duplicate connection with the same session keys),
  and unknown causes (FAILED without a reason: QR timeout, session
  start errors, pre-0.7 agents). Operational investigation; never
  automatically asks the parent to re-pair.

Persistence (`waha_session_failures`, migration 0085): one record per
failure with the original diagnostics (event name, reason code, ban
expiry, sanitized message), the canonical category, the observing
worker, the frozen `notify_disconnected` decision, and
`recovered_at`/`resolution` — NULL while active; a WORKING transition
stamps `resolution='recovered'` (only WORKING establishes actual
recovery — successful pairing / reconnect); a newer failure stamps
`resolution='superseded'` on the open record (the downtime continued
under the new record, never counted as a recovery). Records are
idempotent on the agent's event identity; a FAILED without diagnostics
adopts the open record's frozen classification, mapped status and
notification decision — a reconciliation redelivery can never override
either, and it carries the stored pending effect forward (an already
executed notification is never re-queued; an unfinished one keeps its
original fence). An unknown-cause FAILED never overwrites or closes a
categorized open failure. The classification mapping is centralized in
`echo_v2.domain.waha.classify_waha_failure` /
`status_for_waha_failure` — the worker agent only preserves
diagnostics, never classifies.

Connection-status mapping and parent-notification policy: REPAIR_REQUIRED
maps to pairing_required and notifies (the existing parent reconnection
workflow; duplicates prevented by the pending-effect queue);
UPGRADE_REQUIRED maps to `blocked` (the user cannot act — the
deployment must be upgraded); TemporaryBan maps to `suspended`; every
other OTHER_FAILURE maps to `degraded`; an unknown-cause FAILED maps
to pairing_required only during onboarding (`waha_sessions.
last_working_at` IS NULL — durable connection history, never the
current status: WORKING → STARTING → FAILED on an established session
maps to degraded and does not notify) and to degraded otherwise.
`last_working_at` is backfilled at migration time for every session
with durable evidence of having been live — currently-connected rows
plus any session with `waha_event_inbox` rows (messages only flow
while connected, so the inbox proves a past WORKING even for sessions
that are FAILED / STOPPED / connecting at deployment time). STOPPED
(administrative stop) maps to degraded and never notifies. All of these
reuse the existing lifecycle vocabulary — every downstream consumer
(Ops health rules, provider counts, dashboard pills, the QR flows)
already handles blocked/suspended/degraded as disconnected-without-
re-pairing. When the flag is off, every STOPPED/FAILED maps to
pairing_required and notifies exactly as before.
- QR handling: the agent fetches and forwards QR images; Echo never fetches
  from WAHA. Delayed/stale QRs are discarded (status + event-generation
  re-checks after arrival) — never overwrite a newer QR or resurrect
  pairing after WORKING. QR images are stored short-lived
  (`WAHA_QR_TTL_SECONDS`, default 120) for on-demand re-send on explicit
  user action ([הצג QR] / 'qr'); cleared on pairing; never logged.
- Onboarding integration: `ConnectionConfig.user_id` (new optional field)
  lets the WAHA provisioner persist the assignment before returning.
  `WahaProvisioner` is a pure control-plane adapter — `create_connection`
  allocates+enqueues (no HTTP, returns immediately); `get_status` serves
  the persisted state; `get_pairing_qr` routes by persisted state
  (connected → ALREADY_AUTHORIZED; stopped/failed → enqueue `start` once
  per 60 s cooldown; fresh stored QR → QR_READY; else enqueue `get_qr`).
  The waha branch in `_prepare_instance` skips `_wait_until_ready` (events
  own the transitions) and sends the [הצג QR] button as the manual
  fallback; the on-demand PREPARING path does not start the polling retry
  loop (events deliver). `ProvisionerRouter` gates *new* creates on
  `WAHA_ONBOARDING_ENABLED` (default false — zero behavior change when off)
  and routes everything else by `ref.provider`; the Green pool is disabled
  while WAHA onboarding is enabled. `unpair`/`delete_connection` raise
  `PermanentError`.
- Env: `WAHA_ONBOARDING_ENABLED`, `WAHA_COMMAND_LEASE_SECONDS` (120),
  `WAHA_COMMAND_MAX_ATTEMPTS` (5), `WAHA_COMMAND_POLL_LIMIT` (10),
  `WAHA_QR_TTL_SECONDS` (120), `WAHA_FAILURE_CLASSIFICATION_ENABLED`
  (false), `WAHA_CONNECTING_STALE_SECONDS` (600), plus the existing
  heartbeat/batch vars.
  There are **no** Echo-side WAHA endpoints, API keys or webhook HMAC keys.
- UpCloud agent requirements (implemented in the separate WAHA lab repo):
  poll `/internal/waha/commands` every ~2 s with the worker token;
  execute create/start/get_qr/get_status against 127.0.0.1:3000 (GOWS
  storage policy with `messages=true`; idempotent create — inspect and
  reuse existing sessions; never logout/delete credentials); run a local
  webhook listener for WAHA `session.status` (session lifecycle events
  only, no message webhooks) and forward transitions + QR images to
  `/internal/waha/events`; reconcile WAHA session state after agent
  restarts; retry event delivery on non-2xx with the same `event_id`.
  Full contract: `docs/upcloud-waha-agent-prompt.md`; account-identity
  (`me` object) extension: `docs/waha-agent-account-identity.md`.
- Known limitations: scheduled/digest sends for WAHA-monitored accounts
  still go through the default provider's messaging (WAHA is receive-only
  by design); onboarding QR latency is bounded by the agent's ~2 s poll +
  WAHA session start; a duplicate QR image is possible when the user
  explicitly re-requests while the event path delivers; orphaned sessions
  from permanently failed creates are not garbage-collected (the user's
  next attempt reuses the same session name and enqueues a fresh command).

## WAHA chat metadata sync — group + newsletter display names

The GOWS envelope carries no chat name (`waha_messages.py` sets
`chat_name=None`; verified against live captures), so WAHA groups and
newsletters would display as numeric JIDs. Names are resolved as **mutable
display metadata** through the existing agent command queue — the
WhatsApp chat ID stays the identity:

- **`get_chat_metadata` command** (agent 0.6+): the agent calls
  `GET /api/{s}/channels` + `GET /api/{s}/groups?exclude=participants`
  on its local WAHA (both verified live on 2026.10.1 GOWS — channels use
  lowercase `id`/`name`, groups Go-style `JID`/`Name`; neither list
  paginates) and reports `command_result` with
  `chats: [{id, name}]` for every non-empty name, no truncation. Either
  endpoint failing fails the whole command — Echo never stamps a partial
  sync.
- **Application** (`WahaSessionService._handle_chat_metadata`): names are
  applied to existing `chats.chat_name` / `guard_chat_states.chat_name`
  rows only (ingestion owns row creation) with replace-on-differ
  semantics — a renamed group/channel overwrites the stored name on the
  next sync; an empty new value is never applied. Scheduling columns are
  untouched. `waha_sessions.chat_metadata_synced_at` is stamped only
  after a complete payload; a failed write re-raises so the agent's
  bounded retry re-drives it (`complete_command` is idempotent).
- **One sweep loop** (`services/waha_chat_metadata_sync.py`, env
  `WAHA_CHAT_METADATA_ENABLED`, default false): every ~5 min it enqueues
  `get_chat_metadata` for connected sessions whose sync stamp is NULL
  (never synced — covers freshly connected sessions and the backfill of
  existing chats) or older than `WAHA_CHAT_METADATA_REFRESH_SECONDS`
  (default 24 h — renames surface within this window), and for users
  with unnamed group/newsletter chats (a first message creates the row
  unnamed; the next sweep resolves it). An in-memory per-session
  cooldown (1 h) bounds re-syncs for genuinely nameless chats; the
  queue's own active-command dedup and attempt caps bound everything
  else. No metadata request is ever made per incoming message, and the
  ingestion path is untouched.
- **Display precedence** (`SimpleGuardConversationBuilder`): the
  chat-state name (kept fresh by the sync / provider-supplied names at
  ingestion) takes precedence over historical message-level names, then
  message names, then the raw chat id — so incidents, parent alerts and
  the ops views show the latest synchronized name.
  `chat_name` is never serialized into analyzer prompts (display only).
- A chat that is genuinely nameless on WhatsApp (e.g. GUEST-role
  channels that never synced metadata) keeps its numeric display —
  data, not a bug.
- **Historical records are never rewritten**: incidents
  (`alerted_incidents`), committed assessments and already-sent parent
  alerts keep the `chat_name` they were created with — for pre-sync WAHA
  groups/newsletters that is the numeric chat id. The metadata sync only
  refreshes the live chat state, so every analysis, incident and alert
  created after a chat's name resolves shows the synchronized name. This
  is deliberate: an incident is an immutable audit record of what the
  parent was actually told at that time, and the chat id — not the
  mutable display name — is the identity used for deduplication and
  recurrence matching.
