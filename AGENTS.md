# Echo v2 — Agent Notes

## Verification commands

- **Tests**: `.venv/bin/python -m pytest` (asyncio mode is `auto` — no need to mark async tests)
- **Coverage gate**: `.venv/bin/python -m pytest --cov --cov-report=term-missing --cov-fail-under=95`
- **Lint**: `.venv/bin/ruff check src tests`
- **Format**: `.venv/bin/ruff format src tests` (the codebase is kept fully
  ruff-format clean — run it on changed files before committing;
  `--check` verifies without writing)
- **Type check**: `.venv/bin/mypy` (configured in `pyproject.toml` under `[tool.mypy]`, strict mode)

### Test selection guidance

- Do not run the entire suite for every local edit. Prefer the narrowest relevant test file or group during development.
- Guard unit tests: `.venv/bin/python -m pytest 'tests/**/test_guard*.py' -q`
- Guard review/persistence changes: include `tests/services/test_guard_review_service.py`, `tests/persistence/test_postgres_guard.py`, and `tests/persistence/test_postgres_guard_review.py`; the persistence tests start a Postgres Testcontainer and run migrations.
- Real media E2E tests in `tests/services/test_media_e2e.py` call OpenAI, Modal, or external HTTP services when credentials and fixtures are present. Exclude them from routine local runs with: `.venv/bin/python -m pytest --ignore=tests/services/test_media_e2e.py -q`
- Run `.venv/bin/python -m pytest --durations=30` when investigating slow tests.
- Run the full suite before a PR or for broad changes. CI runs the full suite on Python 3.13.

## Git workflow

- Never push feature work directly to `main`.
- Feature branch names must be unique, meaningful, and briefly describe the work (for example, `feature/add-digest-funnel` or `fix/python310-z-timestamps`).
- Start work from an up-to-date `main` branch on a feature branch:
  `git switch main && git pull --ff-only origin main && git switch -c feature/<short-name>`.
- Push the feature branch and open a pull request targeting `main`.
- Enable GitHub auto-merge with squash: `gh pr merge --auto --squash <PR_NUMBER>`.
- `main` requires the CI check `Test (Python 3.13)`; merge happens automatically after it passes. (Python 3.10 CI was dropped in Dec 2026 — production runs on Render with Python 3.13, and `langsmith>=0.16` requires Python >=3.11, so 3.10 installs fail at dependency resolution. `requires-python` stays `>=3.10`; raising it activates py311 ruff rules code-wide — do that as its own modernization PR.)
- The repository is configured for solo development, so no manual PR approval is required.

## Architecture notes

- `WaitingListService` (the former god service) has been removed.
- Read path: `WaitingListQueryService.current_views()` returns canonical `WaitingForMeView` rows. All surfaces (mini-app, digest, WhatsApp bot cards) consume this single read model.
- Name/phone resolution lives once in `ContactNameResolver` (`services/waiting_for_me_view.py`).
- Mutation/session orchestration lives in `WaitingListActionService` (`services/waiting_list_action_service.py`).
- `BotChannel.send_template` accepts an optional `url_suffix` keyword used by the digest worker to embed a waiting-list session token.

## Incident Tracker (Guard)

- `IncidentTracker` provides semantic deduplication for parent notifications using the `IncidentMatcher` (LLM) and the `alerted_incidents` table.
- Feature flag: `GUARD_INCIDENT_TRACKER_ENABLED` (defaults `false`).
- When enabled, the tracker uses the existing `PostgresUnitOfWork` to atomically persist the incident and its scheduled actions in a single transaction. A PostgreSQL advisory lock (`pg_advisory_xact_lock`) is acquired on the UoW session and held until commit, preventing concurrent workers from creating duplicate incidents.
- When the tracker is active, legacy `reconcile_pending` in `ParentAttentionDeliveryService` and `ExposureDeliveryService` is skipped by the worker to avoid duplicate alerts from the old evidence-diff delivery path.

### Cutover policy

- Before enabling `GUARD_INCIDENT_TRACKER_ENABLED`, drain pending legacy delivery records (`parent_attention_outcomes`, exposure outcomes). The tracker does not process these; once enabled, only `IncidentTracker.reconcile_pending` runs (which is a no-op for the pilot).
- Enable the tracker only after the Postgres integration tests pass (`tests/persistence/test_postgres_incident_tracker_concurrency.py`).

### Pilot limitation

- For the pilot, if scheduling fails, the UoW transaction rolls back (no incident, no schedule) and the error is logged. There is no reconciliation or retry queue — the alert may be missed if no new assessment arrives. This is an explicitly accepted limitation.

### OpenAI incentivized tier (Nov 2026)

- The production OpenAI account runs on the data-sharing incentives program
  (`service_tier=incentivized-tier`): complimentary daily tokens in exchange
  for sharing API traffic with OpenAI — ~10M tokens/day for the mini/Luna
  family (gpt-5.6-luna, gpt-6-luna, Terra, `*-mini`/`*-nano`), ~1M tokens/day
  for the large family (gpt-5.4, gpt-4.1, gpt-4o). The request that crosses
  the daily quota is billed entirely at normal rates; usage beyond continues
  at standard rates.
- Pilot usage fits inside the quotas → invoices ≈ $0. `estimated_cost_usd`
  per event is LIST-PRICE EXPOSURE, not the billed amount. At
  thousands-of-users scale the quotas are irrelevant and list prices apply.
- Prompt caching measured at ~92% for gpt-5.6-luna (stable analysis
  prefixes). Keep prompt prefix order stable — reordering breaks the cache
  and raises cost ~10x.
- Product/compliance note: this tier shares API traffic with OpenAI. For a
  minors' product this is a deliberate decision to revisit (OpenAI org
  settings → data controls).

## Gemini Video Enrichment

- `GeminiVideoSummarizer` (`services/gemini_video_summarizer.py`) provides semantic understanding of WhatsApp videos using Gemini's native video+audio input.
- Feature flag: `GEMINI_VIDEO_ENABLED` (defaults `false`). When disabled, videos fall back to the existing `_video_placeholder` path.
- Default model: `gemini-3.5-flash-lite` (configurable via `GEMINI_VIDEO_MODEL`). Measured ~15s per 16MB video vs ~244s with `gemini-3.8-flash`.
- The whole video file is sent inline (no ffmpeg trimming). A bounded streaming download aborts on overflow with `VideoTooLargeError` (default cap `GEMINI_VIDEO_MAX_BYTES=15MB`), which is marked terminal immediately (no retry).
- Gemini describes; the existing Guard analyzers decide. No risk classification or notification policy is added.
- Videos are always enriched (`_target` returns `MEDIA_SUMMARY` for all videos, including captioned ones). Caption is preserved alongside the Gemini description (`caption | description`).
- Per-kind versioning: `VIDEO_ENRICHMENT_VERSION` (default `2026-10-23.video.1`) is used only for video messages, so existing image/document/audio/link enrichments are not reprocessed on a version bump.
- Processing mode: `GEMINI_VIDEO_MEDIA_PROCESSING` selects `static` (1 FPS frame extraction, Gemini default) or `agentic` (model-driven timeline navigation; the model reads transcripts first and loads only relevant segments on demand). No special pricing — billed per token. Applies only to inline (downloaded) videos; the YouTube path always stays static because its `GEMINI_VIDEO_YOUTUBE_MAX_SECONDS` clipping cap is a static-only feature. Supported by `gemini-3.5-flash-lite` and later Flash models (no model change needed; `gemini-3.7-flash` also works). Google's guidance: agentic is best for long-form video (>5–10 min); on short clips it can use MORE tokens and latency (navigation thought tokens + tool round-trips), so a one-week trial should compare `total_tokens` in `ai_usage_events` before/after (`total_token_count` already includes thought + tool-use tokens, so measured costs stay accurate).

### Environment variables

| Variable | Default | Description |
|---|---|---|
| `GEMINI_VIDEO_ENABLED` | `false` | Enable Gemini video enrichment |
| `GEMINI_API_KEY` | — | Gemini API key (required when enabled) |
| `GEMINI_VIDEO_MODEL` | `gemini-3.5-flash-lite` | Gemini model for video analysis |
| `GEMINI_VIDEO_MAX_BYTES` | `15728640` (15MB) | Max accepted video size; oversized → terminal |
| `GEMINI_VIDEO_MEDIA_PROCESSING` | unset (SDK default: static) | `static` or `agentic` processing for inline videos |
| `VIDEO_ENRICHMENT_VERSION` | `2026-10-23.video.1` | Per-kind enrichment version for videos |

## Video Link Enrichment

- Detects direct video file URLs (`.mp4`/`.mov`/`.webm`/`.mkv`) and YouTube URLs (`/watch`, `youtu.be/`, `/shorts/`, `/embed/`) in text messages and routes them through the existing `GeminiVideoSummarizer` instead of the webpage summarizer.
- Feature flag: `VIDEO_LINK_ENRICHMENT_ENABLED` (defaults `false`). When disabled, video links fall through to the existing `LINK_SUMMARY` webpage path (no behavior change).
- Direct video URLs reuse the existing `summarize_media` path (download → Gemini), including the 15 MB cap, caching, and retries. YouTube URLs use a separate `summarize_youtube` method that passes the URL directly to Gemini via the Interactions API (no local download).
- SSRF guard: the existing `_download_bounded` validates every destination **before** connecting — HTTPS-only, rejects private/loopback/link-local/reserved/cloud-metadata IPs, disables auto-redirects and re-validates each redirect hop. The request to an unsafe destination never happens.
- YouTube cost cap: `GEMINI_VIDEO_YOUTUBE_MAX_SECONDS` (default 60) clips analysis to the first N seconds via Gemini's `video_metadata` (`start_offset`/`end_offset`). Static processing (1 FPS frame extraction) is Gemini's default; clipping is only supported in static mode. If the installed `google-genai` SDK rejects `video_metadata`, the YouTube path raises `MediaSummaryError` (terminal) rather than silently processing the whole video. **Validate with a real YouTube URL before enabling.**
- Fallback: transient Gemini failures use the existing enrichment retry mechanism; permanent failures terminate. No webpage-summarizer fallback is added (the existing `LINK_SUMMARY` path still handles non-video links).
- Cache separation: the enrichment cache is keyed by `(message_id, enrichment_version)`, not `kind`. A distinct `VIDEO_LINK_ENRICHMENT_VERSION` ensures previously-summarized YouTube URLs (under the shared `LINK_SUMMARY` version) are reanalyzed as `VIDEO_LINK_SUMMARY` when the feature is enabled. The old rows remain but are no longer consulted.
- Metrics: `url_kind` (`direct_video` / `youtube`) is classified in `_enrich_message` **before** `_produce` is called, so it is available on both success and failure `media.enrichment.completed/failed` pipeline events. `outcome` is derived from `event_name` in pilot SQL.
- Privacy: `pipeline_events` carries only `url_kind`, not the URL itself. The enrichment text includes the URL for the analyzer's context (same as today's `LINK_SUMMARY`).
- Pilot limitation: YouTube support is preview-only and works for public videos. Private/unlisted videos will fail and terminate (no fallback).

### Environment variables

| Variable | Default | Description |
|---|---|---|
| `VIDEO_LINK_ENRICHMENT_ENABLED` | `false` | Enable video link enrichment |
| `VIDEO_LINK_ENRICHMENT_VERSION` | `2026-10-24.video_link.1` | Per-kind enrichment version for video links |
| `GEMINI_VIDEO_YOUTUBE_MAX_SECONDS` | `60` | Cap YouTube analysis to first N seconds |

## AI Usage & Cost Tracking (PR 1)

- `AiUsageRecorder` (`services/reporting/ai_usage_recorder.py`) captures one
  row per billable AI provider attempt in the `ai_usage_events` table.
- `PricingService` (`services/reporting/pricing_service.py`) estimates USD
  cost from measured usage using versioned YAML rates
  (`src/echo_v2/reporting/pricing.yaml`). Each event stores the active
  `price_version` so historical reports don't change when rates are updated.
- Migration: `0059_ai_usage_events`.
- Cost source semantics: `measured_usage_priced` (provider tokens × YAML
  rates), `fallback_estimate` (assumption-based, e.g. Modal audio minutes),
  `provider_reported` (reserved for invoice reconciliation), `unknown`.
- Every actual provider attempt gets a fresh `invocation_id`. Persistence
  retries reuse the same invocation ID (idempotent upsert). Provider retries
  and manual reanalysis get new invocation IDs (separate rows).
- Usage persistence failure does NOT fail the AI analysis; it is logged and
  surfaced via the recorder's error path.
- Prompt-cache telemetry (Dec 2026): every token call site extracts
  provider-reported cache usage via `extract_cache_usage`
  (`services/reporting/ai_usage_recorder.py`) — OpenAI
  `prompt_tokens_details.cached_tokens`/`cache_write_tokens`, Gemini
  `cached_content_token_count`, Anthropic-style `cache_read_input_tokens`/
  `cache_creation_input_tokens`. Cached reads land in the `cached_tokens`
  column; cache writes in `usage_details.cache_write_tokens`. NULL
  `cached_tokens` means the provider reported no cache telemetry — distinct
  from a reported 0. Pricing already applies `cached_input_per_million` /
  `cache_write_per_million` from `pricing.yaml`.
- Operations Center: the `ai_costs` snapshot section exposes `cache_metrics`
  (per operation/provider/model/price_version over the selected period —
  default 24h): token/request cache hit rates over telemetry-reported calls
  only, `telemetry_coverage`, uncached input tokens, cost without caching,
  estimated savings, and latency. `cache_elapsed_components` preserves the
  same metrics per elapsed-time bucket × component × provider × model ×
  price_version (with latency); `cache_elapsed_buckets` is the
  token-weighted aggregate per bucket (<1m, 1–5m, 5–15m, 15–30m, 30–60m,
  >60m since the previous invocation). The elapsed partition key is
  `child_user_id + coalesce(cache_group, logical_ref) + operation +
  provider + model`: `cache_group` (migration `0077_ai_usage_cache_group`)
  is the dedicated chat-scoped key for call sites whose `logical_ref` is
  not chat-scoped — Guard judges set it from the serialized analyzer
  input (`guard_{type}_judge:{child}:{chat}`) while keeping the
  assessment-level `logical_ref`; analyzers/matcher/WFM use their
  chat-scoped `logical_ref`. Savings compare only cache-eligible events
  (`measured_usage_priced` + cache telemetry) recorded under the current
  `price_version` — historical rate cards show N/A rather than mixing
  eras. All costs are list-price estimates, not provider invoices.
  Rendered as "Prompt cache efficiency" in the Guard admin dashboard.

### Modal cost model

Modal bills per second of compute resources (GPU, CPU, memory), NOT per
minute of audio. Container startup and warm-idle overhead can dominate a
low-volume pilot. The `modal.audio_cost.estimated_usd_per_minute` in
`pricing.yaml` is a configurable effective rate calibrated from actual
Modal billing reports, NOT a published Modal rate.

Recalibration procedure (after each billing period):
1. Export the Modal billing report:
   `modal billing report --start YYYY-MM-01 --end YYYY-MM-01 --show-resources --csv`
2. Sum total Modal cost for the period.
3. Query `ai_usage_events` for total `audio_duration_seconds` where
   `provider='modal'` in the same period.
4. New rate = total_cost / (total_audio_seconds / 60).
5. Update `modal.audio_cost.estimated_usd_per_minute` and bump `version`.

The published GPU-second rates (`modal.gpu_second_usd`) are retained for
reference and future GPU-second metering, but are NOT used for current cost
estimation. `processing_seconds` is stored on each event but is NOT priced
separately — that would double-count overhead already baked into the
per-minute rate.

## Ops digests (connector log monitor)

The echo-whatsapp-connector's hourly LLM log digest is POSTed to
`POST /internal/ops-alerts` (bearer `OPS_ALERT_TOKEN`, constant-time compare)
and persisted in `ops_digests` (idempotent on `worker_id:window_to`; migration
`0061_ops_digests`). Browsed via `GET /api/admin/guard/ops/digests?period=24h|7d`
(admin session cookie, same auth as the other admin routes) and rendered as the
"Ops Digests (24h)" table in the Guard admin health dashboard
(`/api/admin/guard/health`) — click a row for the full happened/resolved/
still-open detail. No push notifications by design (Option B: table + history
only). If `OPS_ALERT_TOKEN` is unset the ingest endpoint returns 503.

## Baileys event_inbox consumption contract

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

### Phase 2 — message consumer + CDN-direct media (Nov 2026)

- `WahaMessageConsumer` (`services/waha_message_consumer.py`, env
  `WAHA_MESSAGE_CONSUMER_ENABLED`, default false) claims pending inbox
  rows (`claim_pending`: pending/failed/expired-lease, attempt-capped,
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
  never persisted — user decision). `download_file` /
  `download_media` accept `file://` from Echo's own resolvers only.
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

## WAHA session management + QR onboarding (Phase 3, agent-based)

Architectural invariant: **all communication across the Echo/worker boundary
is initiated by the worker agent over outbound HTTPS; WAHA itself is never
publicly accessible** (it stays on 127.0.0.1:3000). Echo is the control
plane (placement decisions, state, commands); the per-VM agent is the
execution layer (local WAHA REST API). Echo holds no WAHA credentials.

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
    timestamp}` — a WAHA `session.status` transition observed by the
    agent's local webhook listener.
  - `qr_ready` — `{event_id, worker_id, session, type, status, qr:
    {mimetype, data}, timestamp}` — a pairing QR the agent fetched from
    its local WAHA. `timestamp` is epoch seconds; it orders events (the
    fence ignores older ones; byte-identical QR images are not re-sent).
- Status mapping: STARTING→connecting, SCAN_QR_CODE→pairing_required,
  WORKING→connected (+onboarding confirm), STOPPED/FAILED→pairing_required
  (+disconnect notify); unknown statuses are logged and ignored (never
  regress an established connection). Retry-safe side effects:
  `waha_sessions.pending_effect` keeps a transition's effect queued until
  it completes — a failed confirmation/QR delivery is retried on the next
  event while the state stays committed.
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
  own the transitions) and sends the [הצצ QR] button as the manual
  fallback; the on-demand PREPARING path does not start the polling retry
  loop (events deliver). `ProvisionerRouter` gates *new* creates on
  `WAHA_ONBOARDING_ENABLED` (default false — zero behavior change when off)
  and routes everything else by `ref.provider`; the Green pool is disabled
  while WAHA onboarding is enabled. `unpair`/`delete_connection` raise
  `PermanentError`.
- Env: `WAHA_ONBOARDING_ENABLED`, `WAHA_COMMAND_LEASE_SECONDS` (120),
  `WAHA_COMMAND_MAX_ATTEMPTS` (5), `WAHA_COMMAND_POLL_LIMIT` (10),
  `WAHA_QR_TTL_SECONDS` (120), plus the existing heartbeat/batch vars.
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
- Known limitations: scheduled/digest sends for WAHA-monitored accounts
  still go through the default provider's messaging (WAHA is receive-only
  by design); onboarding QR latency is bounded by the agent's ~2 s poll +
  WAHA session start; a duplicate QR image is possible when the user
  explicitly re-requests while the event path delivers; orphaned sessions
  from permanently failed creates are not garbage-collected (the user's
  next attempt reuses the same session name and enqueues a fresh command).

## Guardian consent audit & privacy policy versioning (commercial launch)

- Consent presentations are durable: every authorization message is preceded
  by persisting a `guardian_consent_challenges` row (migration `0070`) that
  binds guardian, child, enrollment (`guardian_child_links.id`), and the
  exact policy + message versions shown. The WhatsApp button callback is
  `onboarding:authorize:<challenge_token>` (stable command namespace).
- Acceptance is transactional: `GuardianConsentRepository.authorize_with_consent`
  validates + consumes the challenge, inserts the append-only
  `guardian_consents` record (migration `0069`) — copying the PRESENTED
  versions from the challenge, never the currently-deployed constants — and
  authorizes the guardian-child link in ONE Postgres transaction
  (row-locked on the challenge). Concurrent clicks serialize; duplicate
  `provider_event_id`s are only valid against the same challenge + enrollment;
  missing/superseded/consumed/mismatched challenges and legacy token-less
  buttons fail closed with a fresh consent request. Never authorize based on
  "the latest pending enrollment".
- One OPEN challenge per enrollment is a database invariant (migration
  `0071`, partial unique index + create-retry) — a guardian never holds two
  live consent buttons for the same enrollment. Presentation-vs-acceptance
  and revocation-vs-acceptance races converge safely (row-locked).
- Guard-flow QR buttons are enrollment-bound
  (`onboarding:show_qr:<child_user_id>`) and the handler verifies the
  requester's guardianship before provisioning; token-less legacy buttons
  keep the old resolution for rolling deployments. WAHA pairing QRs and
  disconnect notices for an enrolled child are delivered to the AUTHORIZED
  REQUESTING guardian (in-memory pairing-requester hint, re-verified at
  delivery; fallback: most-recently-authorized guardian). Never to an
  unauthorized guardian, never to the child — with no authorized guardian
  the message is dropped.
- An unwired `guardian_consents` repo fails closed at both presentation and
  authorization. Provisioning gates in `start_pairing`, `show_pairing_qr` and
  `_resend_qr` refuse QR/session provisioning for pending-unauthorized child
  enrollments. Links authorized before this audit trail are grandfathered via
  `guardian_authorized_at` (no fabricated consent records, no forced
  re-consent); a re-consent strategy for them is a separate decision.
  Re-enrolling a revoked pair RESETS the old authorization (fresh consent
  required); idempotent replays only resume a currently-authorized link.
- Authorization copy and policy constants live in
  `services/guard_consent.py`; the message links to the immutable
  versioned policy URL `/guard/privacy/versions/{version}`. The body must
  stay within the WhatsApp interactive message limit (1024 chars) —
  `tests/services/test_guard_consent.py` enforces it. If a future copy
  change exceeds the limit, split into a plain-text disclosure followed by
  a shorter interactive consent request — never drop material disclosures.
- Policy versioning procedure: when editing
  `src/echo_v2/app/static/privacy.html`, first copy the current file to
  `src/echo_v2/app/static/privacy_archive/<old-version>.html`, then bump
  `PRIVACY_POLICY_VERSION` and `PRIVACY_POLICY_SHA256` in
  `services/guard_consent.py`. The drift test
  (`test_privacy_policy_sha_matches_registered_constant`) fails if the file
  changes without updating the pinned sha. Archived versions are served at
  `GET /guard/privacy/versions/{version}`.
- Privacy data-flow/retention audit, launch-blocker implementation plans and
  the launch readiness checklist live in `docs/privacy-launch-readiness.md`.

## Guard evaluation (LangSmith-canonical)

- Canonical Gold lives in `tests/evaluation/guard/gold/canonical_v1.json`
  (schema + validation in `src/echo_v2/evals/canonical.py`); legacy
  conversations awaiting review live in `gold/candidates_v1.json` (never
  scored). The old-to-new mapping is `gold/migration_map_v1.json`.
- Runners: `pytest -m eval_security|eval_exposure|eval_security_judge|`
  `eval_exposure_judge|eval_incident_matcher` (umbrella `-m eval_guard`),
  all real-LLM and excluded from default runs. Filters via `GUARD_EVAL_*`
  env vars (case IDs, family, split, limit, repetitions, concurrency,
  report-only, dataset source/version).
- LangSmith sync: `scripts/sync_guard_datasets.py` — dry-run by default,
  `--apply` mutates remote datasets and requires approval; never deletes;
  never overwrites `human_reviewed` examples; skips `real_pseudonymized`
  conversations unless `--allow-real-conversations`.
- `tests/evaluation/guard/guard_peer_safety_raw_he.json` contains
  pseudonymized real minor conversations — keep it untracked and do not
  upload it anywhere without explicit authorization.

## Guard parent feedback review loop (LangSmith annotation queue)

- Closes the quality loop: negative (`not_helpful`) parent feedback on Guard
  alerts → durable review job → LangSmith annotation queue
  (`echo-guard-parent-feedback-negative`) → human review → canonical Gold
  candidates → `scripts/sync_guard_datasets.py` (the only sync mechanism).
- Feature flag: `GUARD_PARENT_FEEDBACK_REVIEW_ENABLED` (default `false`).
  Requires `GUARD_PARENT_FEEDBACK_ANNOTATION_QUEUE_ID` (printed by
  `scripts/setup_guard_parent_feedback_queue.py`), `LANGSMITH_API_KEY` and
  `OBSERVABILITY_HASH_KEY`. Works with `LANGSMITH_TRACING=false` — review
  runs are created explicitly (`client.create_run` with a stable
  per-job UUID), never via production tracing, and no LLM is invoked.
- One review job per distinct negative click: `guard_parent_feedback_review_jobs`
  (migration `0076`), unique on `inbound_message_id` (the duplicate-webhook
  idempotency boundary), enqueued atomically in the same UoW transaction as
  the feedback event (`_persist_and_schedule_thank_you`). Claim/lease/retry
  semantics mirror the judge outbox (`guard_judge_evaluations`).
- Context recovery priority: (1) judge snapshot `serialized_input`
  (byte-exact, but sampled/retention-bound); (2) reconstruction from
  `messages`/`message_enrichments` using the assessment's stored window,
  verified against the assessment's `input_content_hash`
  (`verified`) or marked `incomplete` — never fabricated. Missing
  assessment → skipped (`assessment_missing`).
- Privacy: the review run carries a sanitized snapshot (pseudonymous
  senders, HMAC-hashed child/guardian/chat IDs, child name removed,
  notification first body param replaced). Upload fails closed: purged
  feedback, expired retention window, or unknown provenance skip the job
  with an operational reason. Jobs expire at the feedback retention
  window; terminal rows are deleted after
  `GUARD_PARENT_FEEDBACK_REVIEW_RETENTION_DAYS` (default 90).
- SDK limitation (langsmith 0.16.7): no per-run deletion API. Queue-item
  removal via `scripts/remove_guard_feedback_review_run.py` (items API,
  by item ID); full data removal requires deleting the review project or
  a workspace retention policy. Feedback-config keys are
  `guard_feedback_*`-prefixed (no conflicts with WaitingForMe/Judge keys).
- LangSmith SmithDB migration (Dec 2026): the worker and export use
  `client.runs.retrieve` + `client.annotation_queues.items.*` (async,
  project-UUID-addressed, new `langsmith.NotFoundError`); queue-item
  removal resolves items by run across review statuses. The legacy
  `read_run` / annotation-queue run endpoints are deprecated (removal
  Jan 31, 2027). Completed reviews map to the items API's `archived`
  status; items carry only lookup keys, so the export retrieves each
  run in full (the actual enriched conversation messages).
- Gold promotion: `scripts/export_guard_feedback_candidates.py` (dry-run
  by default) retrieves completed annotations, validates completeness
  (decision, rationale, evidence ⊆ snapshot, `exact`/`verified`
  completeness) and writes a canonical-schema proposal
  (`split=candidate`, `origin=real_pseudonymized` — never synthetic).
  Humans merge approved cases into `gold/canonical_v1.json`; duplicates of
  existing canonical conversations become merge proposals.
- Ops: the Guard health dashboard (`/api/admin/guard/health`) shows a
  "Parent Feedback Review" section (counts only, plus a direct queue
  link) from `guard_parent_feedback_review_jobs` +
  `guard_parent_feedback_events`.
- A parent changing their rating to helpful later does NOT cancel the
  review job: the run exposes the updated effective rating
  (`feedback_changed`) and nothing is auto-interpreted as an analyzer
  correctness label.
