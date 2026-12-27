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
- **Claim eligibility applies BEFORE the claim window's LIMIT**: the
  inbox query excludes events that are terminally failed
  (`attempt_count` exhausted), actively claimed by another worker
  (unexpired lease) or already processed — so a backlog of dead or
  in-flight events can never starve newer messages out of the batch
  window. Ordering (`received_at, id`), `SKIP LOCKED` and the atomic
  upsert claim (whose WHERE clause remains the race-safe gate) are
  unchanged; expired claims stay eligible (the crash safety net), and
  terminal failures remain visible through
  `recent_processing_failures` with their attempt counters and last
  errors.
- In stable-pseudonymized mode (Phase 2E compatibility) the message
  consumer claims through the same contract but pseudonymizes BEFORE
  the first durable write (see "Baileys stable-pseudonymized
  ingestion"); an event is marked processed only after its
  pseudonymized message and required identity state are durably
  committed, and the consumer renews its claim leases while model
  calls run (`touch_claims`).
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
- **Worker vs. delivery health (agent 1.1, migration `0097`)**: the
  heartbeat carries three INDEPENDENT dimensions (contract:
  upcloud-waha-lab `exp/ECHO_API.md`). The `health` field is the
  *worker* dimension only (process + local WAHA API + session
  storage — on agents >= 1.1 NEVER derived from Echo batch POST
  outcomes, which until 1.0 made workers flap "degraded" during
  Echo's stable-mode ingestion gate). The optional `delivery` object
  (fleet + per-session metrics: pending, parked, oldest pending age,
  last successful delivery, consecutive failed cycles, failure
  classes) is persisted as a JSONB snapshot + `delivery_observed_at`
  on `waha_workers` and consumed by the Operations Center
  (`waha_delivery` section). Old agents (pre-1.1) never send it: the
  columns stay NULL and every delivery metric renders as explicitly
  unknown — never healthy, never zero; the upsert clears them when a
  heartbeat stops carrying the object (agent downgrade leaves no
  stale data). Batch ingestion rejection (Echo answering 503/4xx to
  `/internal/waha/batch`) never classifies an online worker as
  offline — availability is heartbeat freshness only; on 1.1 agents
  it is delivery telemetry, on older agents at worst a `degraded`
  worker state.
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
  `scripts/link_waha_session.py --session <name> --user-phone <phone>
  --worker <worker_id>`; one waha connection per user (DB constraint).
  The script also records the `waha_sessions` assignment with the SAME
  invariants as normal provisioning (one row per user, session name
  pinned to one registered worker, never a duplicate assignment, and a
  `create_and_start` command enqueued in the same transaction — an
  assignment never exists without an executable provisioning command;
  the agent's create is idempotent, so an already-paired session is
  reused, not re-created or re-paired). Idempotent re-runs leave an
  existing matching assignment untouched and refuse conflicting ones.
  Lifecycle management (QR, status events) still applies only to
  `echo-*` sessions — a manually linked session keeps the status passed
  with `--status`.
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

- **`MESSAGE_EDIT` protocol events** are EDIT events, not
  conversational messages, in EVERY conversational namespace (private,
  group and `@bot` chats): the parser resolves the target message id
  (`protocolMessage.key.ID` — GOWS serializes the field capitalized;
  the lowercase Baileys-style `key.id` form is accepted for
  compatibility — falling back to `Info.MsgBotInfo.EditTargetID`), the
  edited content (replace semantics — `editedMessage` is the full new
  message) and the edit's own protocol timestamp (`timestampMS`, GOWS's
  capitalized form, with lowercase `timestampMs` accepted; falling
  back to the row timestamp). Engine-decrypted edit rows (the GOWS
  B-shape: the engine's synthetic outer `protocolMessage` wrapping the
  SENDER'S original edit envelope inside `editedMessage.protocolMessage`)
  are unwrapped one level — the inner envelope is authoritative (its
  `key`, `timestampMS` and `editedMessage` carry the edit; verified
  live 2026-12-26, `upcloud-waha-lab`'s
  `exp/ENCRYPTED_EDIT_INVESTIGATION.md`). The consumer APPLIES the
  edit to the already-persisted
  target row — no new message, identity/sender/timestamp preserved —
  through a single atomic repository operation (`apply_edit`) that:
  - **Orders edits monotonically**: the update only wins when it is
    STRICTLY newer (`messages.edited_at` is the ordering guard,
    migration `0099`) — the consumer processes rows by reception order,
    not WhatsApp edit sequence, so an out-of-order, duplicate or
    equal-timestamp edit is a `stale` no-op that never regresses a
    newer edit's final text and never triggers reanalysis on an
    identical redelivery (deterministic first-processed-wins on equal
    timestamps).
  - **Scopes the target**: (user, chat, connection, provider_message_id)
    — an edit can never modify a message of another chat.
  - **Schedules reanalysis**: the target's guard-processed marker is
    cleared (the edited message re-enters the pending analysis batch)
    and the chat's analysis queue is re-armed (`activity_version`
    incremented, the quiet period scheduled from the edit's timestamp)
    — harmful content introduced by an edit is re-analyzed, never just
    stored. A VERIFIED empty-content edit (an explicit empty
    replacement value — an intentional removal such as a cleared text
    or removed caption) applies the empty text through the same path.
  - **Handles a missing target durably**: an edit whose original is
    not yet persisted is marked failed and retried through the
    claim/lease machinery (attempt-capped, visibly failed if the
    original never arrives, with a `waha.edit.retry_exhausted` event
    on the final attempt) — an edit arriving before its original is
    never silently lost. A stale edit (a newer one already won) is a
    completed no-op.
  - **Edit outcome classification** (never silently discard
    potentially meaningful content, never count an edit as contentless
    protocol traffic): an edit that can never be applied completes its
    claim with an EXPLICIT machine-readable `edit_*` outcome code on
    `suppress_reason` — `edit_missing_target` (no target identifier
    resolvable in the payload), `edit_encrypted` (the replacement
    content is end-to-end encrypted inside
    `Message.secretEncryptedMessage` — see below), `edit_unresolved`
    (no text-bearing field carries ANY value: an absent caption or an
    empty replacement object is NOT proof of an intentional removal —
    protobuf default omission and trimmed payloads are
    indistinguishable from removal, so the content is unresolved
    evidence, never applied as empty), `edit_unsupported` (the
    replacement carries only recognized non-text formats — sticker,
    audio, poll — or unrecognized keys) or `edit_malformed`
    (structurally invalid payload). Each outcome records one
    `waha.edit.outcome` pipeline event (dimensions only: outcome code
    and chat namespace) and a structured log line, recorded BEFORE the
    claim completes (durable-by-ordering: a crash or telemetry failure
    between the two leaves the row retryable — the diagnostic is
    replayed at-least-once, never lost); retrying is pointless (the
    classification is deterministic for the stored payload). Recovery
    sources differ BY MODE — the agent deletes its GOWS-side rows after
    ACK, so Echo's inbox row is the only copy: legacy mode retains the
    complete raw envelope in the inbox row (full re-processing
    possible); stable mode retains only the privacy-safe
    `EchoStable.edit_recovery` fields (opaque target id, protocol edit
    timestamp and — for encrypted edits — the CIPHERTEXT envelope,
    which is what a future decryption capability would need), so
    encrypted edits are genuinely recoverable while the other
    non-applicable classes are NOT (their unvalidated replacement
    content is never retained — recovery would require a future
    privacy-reviewed envelope-retention decision; documented
    limitation). A `None` text reaching the
    application layer with a resolved target is a parser-contract
    violation that fails loudly (retried, visibly failed), never a
    silent `stale` no-op. Verified identical for private, group and
    AI-assistant conversations.
  - **Encrypted edits are UNRESOLVED EVIDENCE** (production
    investigation, read-only, 2026-12-26): WhatsApp delivers some edits
    as `secretEncryptedMessage` envelopes (160 rows in the
    2026-12-20..27 window; 139 of their target originals are persisted
    and monitored). whatsmeow (the GOWS engine) implements
    `DecryptSecretEncryptedMessage`, but decryption requires the
    receiving session's STORED per-message secret for the original
    message — whether the WAHA 2026.10.1 GOWS build can supply the
    decrypted replacement content is UNRESOLVED and under
    investigation in the WAHA/GOWS lab (cross-repository follow-up).
    Until then these edits complete with the `edit_encrypted`
    diagnostic outcome — never successfully processed messages,
    never contentless classification — and the Ops Center's WAHA
    ingestion section reports the windowed per-outcome totals
    (`edit_outcomes`, `edit_retry_exhausted`).
  - **Edit fence at the analysis checkpoint** (the concurrent-analysis
    race): the worker passes the per-message `edited_at` values it
    READ with the batch — for EVERY message the analyzer consumed, the
    pending selection AND the previously-processed context window — to
    `commit_batch_outcome`, and the commit validates them all: any
    observed message whose CURRENT `edited_at` changed (or whose row
    vanished) raises the DISTINCT `GuardAnalysisContextConflictError`
    (an expected concurrency conflict, never a generic integrity
    failure) BEFORE anything persists — the transaction rolls back, so
    no stale assessment row, judge job or notification escapes — and
    the retry re-analyzes with the updated context on the schedule the
    edit itself re-armed (the worker records a
    `guard.analysis.stale_context` event, applies NO failure backoff,
    and marks the next successful commit of that chat with
    `reanalysis_after_edit_conflict`). The fence also guards the
    media-deferral commit branch. Normal message ingestion never
    touches `edited_at`, so concurrent ingestion stays unaffected.
    Lock ordering: `apply_edit` takes the chat-state row lock BEFORE
    the message row — the same order the checkpoint takes
    (`_advance_checkpoint_in_session`), and the validation runs while
    the chat-state row lock is held (no edit can land between
    validation and commit), so the two cannot deadlock.

  A streaming bot reply therefore keeps its complete FINAL text with no
  duplicate conversational message. In stable mode the edited text is
  pseudonymized like any message content (the group/private editor's
  P label, the target id and the edit timestamp all preserved in the
  sanitized protocol row).

- **Newsletter edits stay excluded (owner decision, with protocol
  evidence)**: WhatsApp channels DO support admin post edits — but as a
  PLAINTEXT newsletter operation with a different wire format (stanza
  attribute `edit="3"` carrying the replacement in `<plaintext>`,
  addressing the original client message id; verified against
  whatsmeow `send.go`/`sendNewsletter` and Baileys PR #2999's
  WhatsApp Web analysis) — NOT as the E2E-encrypted
  ``Message.protocolMessage`` MESSAGE_EDIT envelope this parser
  handles. Channel edits replace the whole published post (WhatsApp
  refetches the post from the channel), and Echo's newsletter arms
  treat posts as immutable published content by design (per-post
  decisions on frozen posts). Should a `@newsletter` chat ever deliver
  a `protocolMessage` envelope anyway, the parser keeps the historical
  passthrough (a content-free OTHER row) — nothing breaks. The
  Baileys connector is likewise out of scope for edit events: the
  fleet is migrating to WAHA (owner decision), and the Baileys
  receive path remains receive-only legacy without edit extraction.
- **Stable pseudonymization** works unchanged for bot chats: they
  pseudonymize like private chats (`chat_type="private"` — the pinned
  Phase 2B contract), the bot counterpart receives a P label like any
  sender, and the opaque chat id preserves the `@bot` suffix so every
  downstream suffix-based branch (private routing, bot-chat detection)
  keeps working.
- **Downstream routing**: bot chats are private conversations —
  `is_group` is false (only `@g.us` is a group), the standard quiet
  period arms Guard analysis, and the analyzer payloads carry
  `chat_counterpart: "ai_assistant"` (see
  `docs/architecture/guard.md` → Participant representation) so an AI
  assistant is never classified as a suspicious unknown adult merely
  for not being a saved contact.
- **Terminal-rejection self-heal**: `chat_identity_invalid` is a
  structural code, so the failure gate re-validates parked bot-chat
  records on every redelivery — after the namespace fix, the agent's
  parked-message replay (`lab.py parked-replay`) clears the stale
  records and re-ingests the rows without operator database surgery.

## WAHA stable-pseudonymized ingestion (Phase 2C)

Active only when `GUARD_IDENTITY_MODE=stable_pseudonymized` (default
`legacy` — byte-identical ingestion, zero AI calls; NOT activated in
production until Phase 2D verification and the Phase 2E cutover
approval). Wires the Phase 2A participant identity registry and the
Phase 2B identity-pseudonymization service into
`POST /internal/waha/batch` BEFORE the first durable database write.
Components: `services/waha_stable_ingestion.py` (orchestrator +
`DerivedTextPseudonymizer`), `persistence/waha_ingestion_failures.py` /
`postgres_waha_ingestion_failures.py` (held-message records),
migration `0092` (inbox `content_sha256` + `waha_ingestion_failures`),
and the route's `stable_ingestion` branch.

### Flow and transaction boundaries

```
WAHA batch → auth + SHA-256 verification (unchanged)
  → transport deduplication (already-committed duplicates ACK, zero
    model calls) → failure-record gate (terminal/backed-off payloads
    fast-fail, zero model calls)
  → parse the raw GOWS envelopes IN MEMORY (transient; the log-free
    `parse_envelope_fields` core — raw identifiers never logged)
  → resolve sessions → monitored children (unknown session = 503 hold,
    linking recovers it) → split by (child, canonical chat)
  → TX-A: allocate stable P identifiers (Phase 2A advisory-locked,
    idempotent — commits BEFORE the model call; a crash afterwards
    leaves harmless labels that a retry maps identically)
  → trusted roster from THIS batch's GOWS sender display names
    (transient; a plaintext name→P mapping is never persisted)
  → load previously pseudonymized context (≤10, byte-identical,
    timestamp-bounded, never re-transformed) → load E-registry state
  → Phase 2B pseudonymization (NO transaction open; ≤40-message chunks;
    oversized groups partition without losing messages or identity
    consistency — each chunk's context chains the previous chunk's
    transformed output; the shared pseudonymization adapter applies the
    model-facing `GUARD_PSEUDONYMIZATION_CONTEXT_MESSAGES` limit,
    default 10, or 0 to omit all prior messages)
  → TX-B per chunk: staged E state + sanitized inbox rows in ONE
    caller-managed transaction (`synchronous_commit = on`) — either
    both commit or neither does → ACK
```

- **ACK contract preserved exactly**: the response shape is unchanged
  and `sha256` stays the agent's ORIGINAL transport digest of the raw
  envelope (exact-triple verification and revision detection);
  `content_sha256` (nullable, migration `0092`) fingerprints the stored
  SANITIZED payload — the two digests are never conflated. Only
  durably-persisted (or duplicate) triples are ACKed; a non-empty batch
  with nothing committed returns 503 so the agent's bounded redelivery
  retries it. A crash after commit but before ACK is safe: redelivery
  sees only duplicates (zero model calls). Revisions (same key,
  different transport digest) re-pseudonymize and overwrite
  (`revision + 1`, status `pending`) exactly like legacy.
- **Concurrency**: per-chat work is fenced by the E-registry version
  compare-and-swap + the registries' DB advisory locks (cross-instance)
  and an in-process striped per-scope lock; a stale commit reloads and
  re-runs (bounded, `WAHA_STABLE_PSEUDONYMIZATION_STALE_RETRIES`, the
  model call repeating is the documented CAS cost). Groups commit
  independently — one chat's failure never blocks unrelated chats.
- **Failure records** (`waha_ingestion_failures`): content/model-stage
  holds (`unresolved` outcomes, invalid sender identities, malformed
  envelopes, chat identity invalid, registry conflicts, exhaustion)
  persist a sanitized record per transported
  triple `(session, message_id, sha256)` — bounded attempts
  (`WAHA_STABLE_PSEUDONYMIZATION_MAX_ATTEMPTS`, default 3 — reduced from 5 by owner decision 2026-12-24: all replay retry recoveries occurred within two attempts; the fallback-to-analysis worst case halves to ~13.7 min) with
  exponential backoff (`…BACKOFF_SECONDS`, default 60). Phase 2E
  partial-pseudonymization policy: name uncertainty NEVER creates a
  failure record (unresolvable personal names stay verbatim and are
  reported as aggregate partial telemetry on the batch outcome), and a
  terminal MODEL-UNUSABLE record (provider error, deadline, model
  mismatch, invalid/unrepaired plan, or the service's post-run
  output-contract refusals — `immutable_context_violation` /
  `output_contract_violation`, where the runtime's structured output
  altered the immutable previously-pseudonymized context or broke the
  output message contract and is discarded untrusted) ingests through
  the deterministic-identifier-only FALLBACK on the next redelivery —
  technical identifiers stay mandatorily redacted, unresolved personal
  names stay verbatim, no model output is persisted — while every other
  terminal code (invalid envelope, registry integrity) fast-fails on
  every later redelivery (no model call), with recovery = the documented
  operator procedure of deleting the row (or resetting attempts).
  STRUCTURAL terminal codes (`chat_identity_invalid`,
  `sender_identity_invalid`, `envelope_invalid`) are additionally
  re-validated by the gate on every redelivery: when the rejection
  condition no longer holds (a canonicalizer/parser fix deployed after
  the record was written), the record is CLEARED and the message
  re-enters the normal path — self-healing without operator database
  surgery. Terminal rejections are also surfaced per message in the
  batch response's `rejected` list (exact
  `(session, message_id, sha256)` triples with the sanitized code,
  never overlapping `acked`): the agent 1.2 delivery contract parks
  those rows locally instead of retrying them forever.
  Environmental failures (unknown session, missing child
  name, secret mismatch, DB errors) hold WITHOUT a record — the agent's
  redelivery re-checks cheaply and fixing the environment recovers
  immediately.
- **Observability**: AI usage ledger rows per pseudonymization run
  (operation `guard_pseudonymization`; tokens, latency, outcome;
  `None` = missing telemetry, never zero) plus sanitized pipeline
  telemetry (`waha.batch.ingested` metadata, `waha.batch.stable.held`,
  ops-metrics counters) — latency, model calls, token usage, retry and
  stale-retry counts, review-required rate, registry conflicts, held
  counts. No raw content, names or third-party identifiers anywhere.

### Privacy boundary (what durable storage keeps)

The original WAHA envelope is NEVER persisted. The sanitized
GOWS-shaped payload (parsed by the unchanged consumer path) carries
ONLY: the opaque chat id, direction/group flags, P-label senders for
inbound (the monitored child's own JID/push name on outbound — the
child's identity is preserved as agreed), pseudonymized text/captions
and media decryption fields (`URL`, `mediaKey`, `fileSHA256`,
`fileLength`, `mimetype` — `fileName` and every other envelope field
are dropped). Identifier-shaped text runs (phone numbers, JIDs, LIDs —
≥9 digits, JID/LID shapes) become deterministic domain-separated HMAC
tokens (`#<8hex>`, `guard-text-identifier-v1`) before the model call
and in the persisted text: the same number always maps to the same
token with no plaintext mapping stored. Chat display names are not
persisted for GROUP chats in stable mode: their raw chat ids can never
match the pseudonymized chat ids, so group chats display their opaque
id and private chats display the P label (`chat_name` is display-only
and never serialized into analyzer prompts). Quoted-message content, contact cards and reaction payloads
are never persisted (they existed only inside the raw envelope).

The opaque chat id is `<Phase 2A scope fingerprint>@<server>`: the user
part IS the registry scope (an HMAC of child + canonical chat —
already the only scope representation the registries persist), so the
stored id is stable per (child, chat) and structurally re-derivable
into the registry scope after ingestion (the derived-text boundary
uses this); the server suffix is preserved verbatim so every
suffix-based branch (newsletter routing, group detection, display
precedence) keeps working unchanged.

### Media and non-text messages

Media capabilities are preserved end-to-end: the sanitized payload
keeps the CDN-direct decryption fields, so the existing
`WahaMediaUrlResolver` → HKDF/AES decryption → transcription path works
unchanged. Captions are message text and are pseudonymized at
ingestion. Derived text produced AFTER ingestion (audio transcripts,
image/video/link/document summaries) passes the
`DerivedTextPseudonymizer` boundary inside `MediaEnrichmentService`
before it is durably stored in `message_enrichments`: the derived text
is pseudonymized through the same Phase 2B service with the
persisted-context and E-registry state re-derived from the
pseudonymized chat id (the roster is empty — no name→P mapping exists
at enrichment time, so names in derived text resolve to E labels
consistently through the durable E registry). A refusal raises a
sanitized error and takes the enrichment pipeline's own retry/backoff
machinery (terminal after its attempt budget) — the raw derived text is
never persisted and media is never silently disabled. The E-state
commit for derived text is not atomic with the enrichment write; the
transform is idempotent, so a crash between them reproduces identical
labels on retry. Reactions/stickers: sticker media flows like other
media; reaction payloads carry no text and their content is not
persisted (their rows persist as kind `OTHER` with the message id and
routing intact). History-sync replays persist a truthy `SourceWebMsg`
marker only (no content, no P allocation, no model call) and the
consumer suppresses them exactly as in legacy. The Echo bot's own
excluded service chat carries an explicit `EchoStable.suppress` marker
(`ProviderMessageEvent.suppress_reason`) — durably received,
consumer-suppressed before routing, with no third-party fields at all.

### Identity rules (Phase 2A contract, enforced here)

P identifiers are allocated exclusively through the Phase 2A registry
(before any model call, idempotently); the monitored child is identified
by direction and never receives a P label; identity is never inferred
from display names; labels are never renumbered or rotated; scope =
(monitored child, canonical chat). Private (1:1) chats whose inbound
envelope lacks `Info.Sender` fall back to the chat JID (the exact
counterpart equivalence — not a guess); groups have no fallback (a
missing sender holds the message with `sender_identity_invalid`).
**The newsletter exemption (Phase 2D review)**: `@newsletter` posts
are published channel content and NEVER enter the pseudonymization
pipeline — at the batch boundary they split off to the EXISTING
(legacy) ingestion path with the original channel id, text, dedup
and revision semantics (zero model calls, zero identity/name-registry
allocations, no HMAC scope, no participant sender identity required;
`content_sha256` stays NULL). Newsletter posts are durably written
BEFORE the private/group work, so a pseudonymization failure in a
conversation chat never prevents channel ingestion and ACK within the
same batch (partial ACK). Downstream, newsletter chats are exempt
from the stable-mode P identifier contract (channel posts keep their
natural senders — `resolve_sender_labels` uses the legacy derivation
for `@newsletter` chats, in production and review reconstruction) and
from the media-derived-text pseudonymization boundary
(`DerivedTextPseudonymizer` returns newsletter-derived text verbatim);
the chat-metadata sync keeps running in stable mode (newsletter
channel names apply exactly like legacy; group names can never match
the pseudonymized group ids, so no third-party group display name is
ever stored). The known LID↔phone namespace split
remains: no equivalences are invented. Stable-mode analysis (Phase 1)
consumes the persisted P labels unchanged — the consumer routes
sanitized rows through the existing `ChatIngestionService` into
`messages` with `sender_name` = the P label and the pseudonymized
`chat_id`, and the messages-table dedup
`(connection_id, provider_message_id)` prevents any second
transformation downstream.

### Configuration

`GUARD_IDENTITY_MODE=stable_pseudonymized` (fail-closed at startup:
requires `GUARD_PSEUDONYMIZATION_MODEL`, `GUARD_IDENTITY_HMAC_SECRET`
(≥32 bytes) and `OPENAI_API_KEY` — startup refuses rather than
silently falling back to legacy ingestion), plus the Phase 2B
`GUARD_PSEUDONYMIZATION_*` settings and
`WAHA_STABLE_PSEUDONYMIZATION_MAX_ATTEMPTS` (5) /
`…_BACKOFF_SECONDS` (60) / `…_STALE_RETRIES` (3). The pseudonymization
provider runs on a PLAIN httpx client (never LangSmith-wrapped) through
the approved OpenAI infrastructure.

### Known limitations (Phase 2D inputs)

- A legacy→stable switch starts NEW chat rows for the same physical
  chats (the pseudonymized chat id differs from the raw JID);
  historical messages are never migrated or rewritten, and
  legacy-era rows are never context (they fail the P contract).
- The roster is batch-local; participants appearing in different batches
  carry no display-name evidence across batches (registry labels stay
  stable — only the model's roster context is batch-scoped). Names in
  media-derived text become E labels (not P labels).
- Consumer backlog can make the pseudonymization context slightly
  stale; identity consistency is registry-backed, not context-backed.
- Unlinked sessions cannot be stably ingested (503 until linked);
  linking must precede stable ingestion for a session.
- The batch endpoint's latency now includes the pseudonymization model
  call (bounded by the Phase 2B timeout; concurrent across chat groups)
  — a client disconnect mid-processing is safe (idempotent
  redelivery).
- Phase 2D must run the comprehensive production-shaped replay,
  fault-injection, concurrency and regression evaluation before any
  production activation (Phase 2E): resend storms, agent timeout
  interactions, E/P consistency over long windows, derived-text refusal
  rates, and the metadata-sync-disabled display behavior.

### Phase 2C review fixes (Dec 2026)

Four review findings were closed on this branch, keeping the unified
P-identity architecture unchanged:

1. **Persisted sender-name mappings** — whenever a sender receives or
   reuses a P identifier, the HMAC of their normalized push name is
   persisted as an ``alias``-kind key bound to that identifier
   (migration ``0094``; never a plaintext name). A name mentioned in a
   LATER batch — with the original sender absent — resolves to their P
   through the persisted alias. The same name hash may map to SEVERAL
   labels (two participants sharing a name never overwrite each
   other's association); an existing association is never reassigned,
   and distinct authoritative identities are never merged by name.
2. **Historical ambiguity resolution** — the deterministic
   alternative-identity candidate set now includes HISTORICAL name
   associations (alias hash → labels, loaded from the unified
   registry; the surface is hashed in memory — no plaintext name is
   recovered or persisted). A mention of a name carried by two
   inactive participants becomes ``P1/P3``; with the monitored child
   also carrying the name, ``monitored_child/P1/P3``. No new P is
   allocated for an ambiguity between existing candidates; contextual
   disambiguation (roster links, self-identification) still wins when
   sufficiently supported. Media-derived text resolves through the
   same boundary (the derived-text transform passes the complete
   historical candidate index).
3. **Complete technical identifier redaction** — JID/LID shapes
   (digits + optional device suffix + a known server namespace) are
   ALWAYS redacted regardless of digit count — the server suffix
   proves the run is an identifier, so short LIDs (``123456@lid``)
   can never survive — while bare phone-number-shaped runs keep the
   ≥9-digit threshold (prices, times and short numeric text are
   preserved).
4. **Exact legacy cognitive prompt** — the alternative-identity
   explanation in the Cognitive Analyzer's identity prompt is an
   EXPLICIT OPT-IN (``alternative_identities``, guardmyteen_ai
   ``fbc28a0``): ``GUARD_IDENTITY_MODE=legacy`` keeps the historical
   prompt byte-identically (frozen hash pinned by tests), constructs
   no pseudonymization service, performs zero identity-registry
   allocations, and changes no analyzer input construction,
   notification or analysis behavior.

## Baileys stable-pseudonymized ingestion (Phase 2E compatibility)

Extends the stable-pseudonymized identity architecture to children
monitored through the **Baileys connector** — the final compatibility
step before any Phase 2E cutover decision: existing Baileys users keep
operating normally when `GUARD_IDENTITY_MODE=stable_pseudonymized` is
activated, with **no WAHA migration, no re-pairing, and no user
deletion**. Active only under the flag (default `legacy` — the
consumer's per-event loop is byte-identical, zero AI calls; production
stays in legacy mode until the Phase 2E cutover approval). Components:
`services/baileys_stable_ingestion.py` (the thin adapter +
orchestrator), the stable branch of `BaileysMessageConsumer`
(`services/baileys_message_consumer.py`), and
`BaileysEventRepository.touch_claims` (lease renewal).

### Ingestion path (the existing one, unchanged)

```
whatsapp_connector.event_inbox
  → BaileysMessageConsumer.claim_batch (unchanged claim/lease/dedup/
    ledger/retry semantics)
  → payload parse + user resolution (transient — never logged)
  → BaileysStableIngestionService.process_batch
      · excluded service chats: claim completes, nothing ingested
        (no model call, no registry allocation)
      · @newsletter posts: the ORIGINAL event routes through the
        existing ChatIngestionService verbatim (the newsletter
        exemption — zero model calls)
      · private/group messages: split by (monitored child, canonical
        chat) → TX-A P allocation (idempotent, BEFORE the model call)
        → batch-local roster from the connector's sender display names
        → previously pseudonymized context → Phase 2B pseudonymization
        (no transaction open, ≤40-message chunks) → staged name-key
        commit (idempotent, append-only, BEFORE the messages) →
        sanitized ProviderMessageEvent → ChatIngestionService →
        messages
  → complete_claimed_event ONLY after both commits are durable
```

Everything reused from the provider-neutral implementation — the
Phase 2A registry, the Phase 2B service (model, prompts,
deterministic replacement), the HMAC secret/fingerprint formulas, the
persistent identity mappings, `redact_text_identifiers`,
`pseudonymized_chat_id` (the same scope fingerprint per (child,
canonical chat) — for the same child and chat, WAHA and Baileys
produce the IDENTICAL pseudonymized chat id and P labels),
`list_pseudonymized_context`, and the ambiguous-identity handling.
The only extracted component is `add_roster_alias` (the
identifier-shaped roster filter, shared by both providers). Nothing
provider-specific is re-implemented: the adapter maps
`BaileysMessageEvent` (connector `sender.canonical_id` /
`sender.display_name`) onto the existing pseudonymization input
contract with the SAME identity semantics as WAHA — a private chat's
missing sender falls back to the chat JID (the exact counterpart
equivalence); groups without a sender hold
(`sender_identity_invalid`); the monitored child is identified by
direction and keeps their own sender identity on outbound; no
LID↔phone equivalences are invented.

### Transaction boundaries and reliability

- **Commit order** (the Phase 2C contract adapted to this path): P
  allocation commits in its own transaction BEFORE any model call
  (idempotent — a crash leaves harmless labels a retry maps
  identically); the staged name keys commit in their own
  append-only transaction BEFORE their messages (a name→P
  association may never be lost while its message persists — the
  messages-table insert would otherwise reference a label a later
  batch could not resolve); each message persists through the
  EXISTING `ChatIngestionService` (message + chat state + guard
  scheduling in one transaction, dedup
  `(connection_id, provider_message_id)`). The claim is marked
  processed only after both commits.
- **Committed-message fast path**: before any identity allocation or
  model call, messages already durably committed under the stable
  contract (same connection + this scope's pseudonymized chat id —
  `existing_stable_message_ids`) complete their claims with ZERO
  model calls and no registry mutation. Duplicate deliveries under
  new event ids, crash-after-commit redeliveries and partial-batch
  redeliveries never re-pseudonymize; a legacy-era row (raw chat id)
  never matches the pseudonymized id, so it is never mistaken for a
  stable-pseudonymized row. Two claimed events carrying the SAME
  durable message are deduplicated to one pseudonymization request
  and share their primary's outcome.
- **Recovery** — every crash point is idempotent: a crash between
  the name-key commit and the message insert, after the message
  insert but before the claim completion, or mid-batch, leaves the
  event unprocessed; the existing lease-based re-claim re-runs the
  same idempotent steps (registry mappings, append-only name keys,
  message dedup, the committed-message fast path) and completes. One
  chat's failure never blocks unrelated chats (independent per-group
  commits, gathered concurrently).
- **Failure semantics** — the existing Baileys ledger (no
  `waha_ingestion_failures` records): a chat that cannot be
  pseudonymized fails its events with a SANITIZED code
  (`review_required`, `provider_error`, `sender_identity_invalid`,
  `child_name_missing`, `registry_conflict`, `identity_exhausted`,
  `identity_key_mismatch`, `error_<Type>`) through `mark_failed`;
  the existing attempt-capped lease retry bounds the re-runs. Every
  claimed event receives EXACTLY ONE outcome: completed, failed with
  a sanitized code, or DEFERRED when a ≤40-message chunk held and
  the event was never examined (later chunks and uncommitted
  pass-through events). A deferral (`defer_claimed`, code
  `chunk_not_attempted`) keeps the ledger row re-claimable exactly
  like a failure but REFUNDS the claim's attempt increment — the
  attempt budget counts only EXAMINED attempts, so a persistently
  failing earlier chunk can never exhaust a deferred event's attempt
  cap before the event is examined even once (once the earlier chunk
  goes terminal, the claim window reaches the deferred events and
  they are examined with a fresh budget). Already-committed chunks
  stay completed; never-attempted events are never charged with a
  model failure they never ran. Nothing raw is ever persisted, and
  there is no legacy fallback.
- **Claim leases vs model latency** — pseudonymization can outlast
  the claim lease, so the stable consumer path runs a lease-renewal
  loop (`touch_claims`, cadence `lease_seconds/3`): a live worker's
  claim never expires mid-batch (only rows still `claimed` by THIS
  worker are touched — a stolen or completed claim is never
  resurrected), while a dead worker's claim still expires and is
  re-claimed idempotently by another worker.
- **Observability** — AI usage ledger rows per pseudonymization run
  (operation `guard_pseudonymization`, identical to the WAHA path)
  plus sanitized batch-level logs (counts, model calls, latency,
  failure codes). Raw names, phone numbers, JIDs, LIDs, payloads
  and message content never reach logs on this path.

### Privacy boundary (what durable storage keeps)

The connector's `event_inbox` row remains the temporary raw-message
transport buffer (an explicitly accepted transitional limitation —
unchanged from legacy mode). `messages` and every downstream store
receive ONLY sanitized values: P-label senders for inbound (the
monitored child's own identity preserved on outbound, as agreed),
the opaque chat id, pseudonymized text with identifier-shaped runs
as deterministic HMAC tokens, and media routing/decryption fields
WITHOUT the file name (mirroring the WAHA `fileName` drop — the
existing media enrichment and derived-text boundary work
unchanged). Third-party chat display names are never persisted
(`chat_name=None`): groups display the opaque id, private chats the
P label. Newsletter chats keep the original channel id, text and
metadata exactly like legacy (published channel content).

**Raw-event cleanup proposal** (no production data is deleted in
this change): the existing retention mechanism already covers the
stable path — `complete_claimed_event` marks the transport row
`processed_at` in the same transaction as the ledger update, and
the connector's own retention sweep deletes consumed rows after 7
days (vs the 30-day never-consumed safety valve). A cutover
prerequisite decision for Phase 2E: consider shortening the
connector's 7-day consumed-row retention once stable mode is
active (the sanitized message is durable after the claim
completes, so the raw buffer's holding period is the only reason
raw content survives processing at all) — a connector-side change,
deliberate and separately deployed.

### Testing

`tests/persistence/test_baileys_stable_ingestion.py` (production-
shaped, synthetic connector events through the REAL stack on a
migrated Postgres): private/group/lid chats, multiple chats and
children per batch, consecutive batches with stable labels and
byte-identical context, fresh-service restart semantics, the
monitored child's preserved identity, ambiguous names
(distinct senders never merged; `P1/P2` alternative tokens),
phone/JID redaction, duplicate delivery (zero redundant model
calls), concurrent workers and the allocation fence, worker restart
after a partial commit (zero redundant model calls), partial failure
+ ledger retry, the 50-message two-chunk batch (first-chunk failure
→ the never-attempted events are DEFERRED with no retry-attempt
consumption and outlive a terminally failing first chunk; full
recovery without duplicates), partial-batch commit + redelivery with
the model down (committed messages complete with zero model calls),
same-batch duplicate events sharing one outcome, a legacy row never
treated as committed, media fields (file name dropped), newsletter
bypass, the excluded service chat, the legacy→stable cutover (legacy
rows never context, never valid stable-mode analysis input), lease
renewal, unknown connections, and a privacy-sentinel sweep across
every durable store. `tests/persistence/test_postgres_baileys_events.py`
pins the claim-eligibility-before-LIMIT contract (terminal failures
and active claims never starve newer events; expired claims stay
eligible; terminal failures stay operationally visible). The final
test proves cross-provider equivalence: the same logical conversation
through the WAHA stack and the Baileys stack persists the IDENTICAL
analyzer-relevant shape (opaque chat id, P labels, texts,
directions), differing only in genuinely provider-specific fields.
The WAHA Phase 2C/2D regression suite runs unchanged.

## Pseudonymization Phase 2D — verification (Dec 2026, implemented)

The comprehensive verification of the stable-mode pipeline required
before any Phase 2E production cutover. **Findings, measurements and
the conditional-GO recommendation live in the dated report
`tests/evaluation/pseudonymization/PHASE_2D_REPORT_2026-12-23.md`**
(machine-readable results under the git-ignored
`tests/evaluation/results/phase2d_*.json`). Components:

- **Identity quality** (2D.1): the identity evaluation datasets
  (synthetic fixtures, production-derived gold, Hebrew contrast pairs)
  are pinned to the unified P namespace — external people draw the
  NEXT P label of a scope's shared sequence; same-name collisions
  become explicit alternative-identity tokens (`P1/P2`,
  `monitored_child/P1`); the evaluation harness seeds `next_label`
  above every roster/sender label (the Phase 2A contract). Live
  command: `scripts/evaluate_guard_pseudonymization.py` (see
  `docs/cli-reference.md`).
- **Live production-shaped replay** (2D.2):
  `scripts/replay_waha_identity_batches_live.py` — the scrubbed
  `waha-identity-replay-v1` fixture through the REAL stack (throwaway
  migrated testcontainer Postgres, real registries/services/orchestrator,
  real model). The fixture's pre-unification `E1` expectation maps to
  the unified `P5` label via the script's pinned, documented
  adaptation table.
- **Cognitive regression** (2D.3):
  `scripts/evaluate_cognitive_pseudonymization.py` — paired
  original-vs-pseudonymized evaluation on the canonical cognitive gold
  (expansion validated against the recorded gold-run snapshot hashes)
  plus the focused identity-reference fixture
  (`cognitive_identity_focus_v1.json`, proposed labels pending owner
  approval).
- **Load / failure injection** (2D.4):
  `scripts/load_test_waha_stable_ingestion.py` — measured pilot runs
  (`--live`) and calibrated synthetic-provider scenarios (scale,
  slow-model, rate-limit, outage+recovery, db-slow,
  same-chat-concurrency) with measured-vs-simulated labeling.
- **Deterministic integration coverage**: the Phase 2C suite plus the
  Phase 2D tests (crash-after-commit-before-ACK redelivery,
  overlapping-batch ACK exactness, out-of-order revisions, multi-child
  namespace isolation, late messages/multi-week gaps, fresh-engine
  restart, model timeout, DB commit failure, privacy sentinel sweep
  across all durable stores).
- **Pinned runtime**: guardmyteen_ai `a7e7c48` at Phase 2D (the strict
  structured-output schema emission fix; every live call failed before
  it) plus the unified-namespace commits; `d27bb05` (Phase 2E
  precondition) fixes the harm-identification validation (a
  context-only harm is filtered instead of invalidating the whole
  identification output — see "Phase 2E preconditions" below). Never
  activate Phase 2E without a live end-to-end model call in
  verification.

Production remains in `legacy` mode; Phase 2E requires the owner's
explicit approval of the Phase 2D report's findings and configuration.

## Phase 2E preconditions — verification (Dec 2026, implemented)

The three remaining issues the owner required before any Phase 2E
cutover decision, verified on the Phase 2D pipeline (production
remains in `legacy` mode throughout; nothing here activates stable
mode):

- **Agent timeout compatibility (the 2D.2 UNKNOWN)**: the actual
  UpCloud lab agent (`exp/agent.py`, agent 0.9) raises its `/batch`
  HTTP timeout from 30 s to **480 s** — Echo's stable mode bounds ONE
  batch POST at `ceil(200 messages / 40-message chunks) × 90 s model
  timeout = 450 s` + DB overhead (chunks are sequential per chat; the
  90 s model deadline wraps the whole repair loop; Render's router
  allows HTTP responses up to 100 minutes, so the platform is not the
  binding constraint). The registration heartbeat moved to its own
  daemon thread so its ~30 s cadence survives slow batches (worker
  availability is derived from it). A too-short timeout never lost
  messages (rows are retained and redelivered; the endpoint is
  idempotent — verified end-to-end) but every abort caused redundant
  model work on redelivery (measured: a 200-message slow-model batch
  took 150.8 s end-to-end; 30 s timeout → abort-driven redundant
  chunk re-runs + transient pile-up DB errors; 480 s → one POST,
  exactly the 5 chunk calls). Real-agent E2E coverage:
  `tests/persistence/test_waha_agent_e2e.py` (runs the actual lab
  agent as a subprocess against the real stack over real HTTP;
  skips without the lab checkout — `WAHA_LAB_AGENT`).
- **FOCUS01 root cause (2D finding F6)**: traced live through every
  cognitive stage — situation discovery, message mapping,
  understanding (identity: target ✓) all succeeded; the harm signal
  was lost at the harm-identification VALIDATION: the model
  legitimately lists harms grounded entirely in previous context
  messages (the previous analysis window's signals), and one
  context-only harm invalidated the ENTIRE identification output —
  including valid latest-window harms listed alongside — producing an
  unresolved run and losing the alert. Identity-representation
  independent (reproduced 2/3 with original names vs the pseudonymized
  form). Fix (guardmyteen `d27bb05`, prompts unchanged): per-harm
  mapped-latest evidence becomes a deterministic FILTER (a
  context-only harm belongs to the previous window; the freshness
  invariant is preserved — an alert still cites current-window
  evidence, re-checked in `alert_payload`); structural violations
  stay fatal; an output whose overall evidence cites the latest
  window while no harm is grounded in it fails safe (unresolved,
  human review — never a negative). Contrast cases: FOCUS09 (the
  original-name minimal pair) and FOCUS10 (a previous-window insult
  explicitly resolved — never an alert) in
  `cognitive_identity_focus_v1.json`; FOCUS01's evidence expectation
  re-pinned to the latest-window alert signal.
- **Production-realistic hold rate (2D.3's gating risk)**: the
  production ingestion patterns are extracted read-only as aggregates
  (`scripts/extract_waha_batch_shape_stats.py`, pinned at
  `waha_batch_shape_stats_v1.json`) and the replay fixture builder +
  live runner (`scripts/build_waha_production_shape_replay.py`,
  `scripts/replay_waha_production_shapes_live.py`) measure the hold
  rate on ≥500 production-shaped batches with content reused verbatim
  from the privacy-reviewed fixtures (no invented participant-name
  associations): first-attempt/recovery/terminal rates, failure
  reasons, time-to-ingestion, and the paired cognitive impact. The
  measured results and the GO/NO-GO recommendation live in the dated
  report `tests/evaluation/pseudonymization/PHASE_2E_PRECONDITIONS_REPORT_2026-12-24.md`.

**Phase 2E compatibility (Dec 2026, implemented, default-off)**: the
Baileys stable-pseudonymized ingestion above extends stable mode to
existing Baileys users (no WAHA migration, no re-pairing, no user
deletion), removing the former WAHA-only limitation. It is implemented
and tested but NOT activated anywhere; production remains in `legacy`
mode, and the Phase 2E cutover still requires the owner's explicit
sign-off of the Phase 2D/2E-preconditions reports plus the additional
cutover prerequisites those reports list (the agent 0.9 deployment,
the staffed review-required procedure, and — newly applicable — the
Baileys consumer's `BAILEYS_MESSAGE_CONSUMER_ENABLED` must be on for
the child fleet being cut over, with the same fail-closed startup
validation covering the shared pipeline configuration).

## Partial-pseudonymization policy (Dec 2026, owner-directed)

The revised identity-pseudonymization failure policy (the Phase 2E
preconditions report's Section 5): **uncertainty about personal names
must not block child safety monitoring** — partial pseudonymization is
preferred over withholding an entire message or conversation from
analysis. GuardMyTeen runtime `d386fa7` (the merged integration pin:
the partial-policy line `a36d577` + the deadline-semantics fix
`89e8a67` + the owner's Newsletter V2 integration line + the
immutable-context-anchor fix `0d345fa` — previous messages are
read-only for plan mentions; a plan mention anchored to an immutable
context message is refused locally, never held and never relocated).

- **Personal names are best-effort**: per-mention name-class
  validation failures (child-name/alias protection, participant-link
  roster match, explicit self-identification, unknown P participant,
  E-entity contracts, alternative-identity support, same-name entity
  collisions, conflicting previous entity aliases, registry-ID
  collapse) are LOCAL refusals — the mention is dropped, its name
  stays verbatim, every validated replacement applies independently.
  Distinct authoritative identities are never merged by name.
  Unresolved name positions (coverage gaps, refused mentions,
  preserved ambiguity without a deterministic alternative token) are
  reported as aggregate counts — never a review block, never a raw
  name in telemetry. The runtime's repair loop still retries name
  refusals (improving name-replacement recall) and accepts the BEST
  application.
- **Technical identifiers remain mandatory and fail-closed**: phone
  numbers, JIDs, LIDs and chat identifiers always undergo
  deterministic pseudonymization; technical privacy failures, registry
  integrity failures and invalid envelopes hold. A TERMINAL
  model-unusable failure record (provider error, deadline, model
  mismatch, invalid plan, structural plan failures, or the service's
  post-run output-contract refusals `immutable_context_violation` /
  `output_contract_violation`) routes to the
  deterministic-identifier-only FALLBACK: bounded model retries
  exhausted, ingestion proceeds with unresolved personal names
  verbatim and no model output persisted — monitoring continuity over
  name privacy for the model-unavailable window.
- **Telemetry** (aggregate only): fully-pseudonymized /
  partially-pseudonymized message counts, unresolved-name-mention
  counts, ambiguous-alternative counts, model-unavailable fallback
  counts and genuinely-blocking technical holds — on the batch
  outcome and the AI usage ledger; name-replacement recall is measured
  by the evaluation suites separately from ingestion success.
- **Echo-side child-alias protection** strips alias-replacing mentions
  and re-applies the plan (a local refusal), never a hold.

### WAHA compatibility monitoring

The optional independent `WAHA_UPGRADE_MONITOR_ENABLED` background task
records hourly external version/repository observations (see Ops Center).
It uses existing heartbeat resource version data and classified session
failures. It neither connects to individual WhatsApp sessions nor issues
management commands, upgrades, restarts, or re-pairing requests.
