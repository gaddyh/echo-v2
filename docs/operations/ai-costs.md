# AI Usage & Cost Tracking — Operations

Read this document when working on: the `ai_usage_events` ledger,
`PricingService`/`pricing.yaml`, provider usage extraction, prompt-cache
telemetry, cost reporting, Modal cost calibration, or when investigating
AI costs or cache efficiency (see also `docs/operations/ops-center.md`
for where these numbers are rendered).

## AI usage ledger

- `AiUsageRecorder` (`services/reporting/ai_usage_recorder.py`) captures
  one row per billable AI provider attempt in the `ai_usage_events`
  table (migration `0059`).
- `PricingService` (`services/reporting/pricing_service.py`) estimates
  USD cost from measured usage using versioned YAML rates
  (`src/echo_v2/reporting/pricing.yaml`). Each event stores the active
  `price_version` so historical reports don't change when rates are
  updated.
- Cost source semantics: `measured_usage_priced` (provider tokens ×
  YAML rates), `fallback_estimate` (assumption-based, e.g. Modal audio
  minutes), `provider_reported` (reserved for invoice reconciliation),
  `unknown`.
- Every actual provider attempt gets a fresh `invocation_id`. Persistence
  retries reuse the same invocation ID (idempotent upsert). Provider
  retries and manual reanalysis get new invocation IDs (separate rows).
- Usage persistence failure does NOT fail the AI analysis; it is logged
  and surfaced via the recorder's error path.
- Cognitive Analyzer batches (`GUARD_ANALYSIS_MODE=cognitive_shadow` /
  `cognitive`, default off) use a **two-tier ledger**:
  - `guard_cognitive_stage` — one **billable row per actual model call**
    (stage, actual model, input/output tokens, duration, outcome,
    calculated cost; `parent_invocation_id` links the call to its batch;
    `execution_mode` and `channel` in `usage_details`). Rows persist
    independently as each call completes, so calls made before a batch
    fails or times out stay in the ledger. The shared package's
    `Completion.cached_input_tokens` and `cache_write_tokens` are
    recorded on each billable stage row when reported by the provider.
    Historical rows and missing telemetry remain NULL, never inferred.
    Failed calls with unknown tokens are priced via the
    standard fallback assumptions (`cost_source='fallback_estimate'`).
  - `guard_cognitive` — one **non-billable batch marker** per batch
    (`usage_details.ledger_role='batch_marker'`, `billable=False` → cost
    NULL, `cost_source='unknown'`, no token columns): window processing,
    the policy decision, runtime status, calls by stage and the
    end-to-end `duration_ms`. Batch token totals live in
    `usage_details.cognitive_input_tokens/cognitive_output_tokens`.
  - **Double-count prevention**: from the change onward no batch has
    both a priced marker and priced stage rows — all cost and token
    columns live on the stage rows; historical pre-change marker rows
    keep their recorded costs and tokens untouched, so window sums are
    correct in both eras. Markers (not billable) stay explicitly
    distinguishable from unknown-cost calls and fallback-estimated calls.
  - **Marker exclusion from call metrics**: non-billable markers
    (`ledger_role='batch_marker'`) are batch dimension records, not
    provider calls — every Ops Center cost query excludes them from
    provider-call counts, unknown-cost counts, priced-coverage
    denominators, provider latency metrics and the monthly projection
    eligibility (`monthly_run_rate_usd` stays eligible when all actual
    calls are priced). Historical pre-change marker rows carry no
    `ledger_role` and keep their aggregate treatment in every query.
  - **Cancelled attempts**: in-flight calls cancelled by the batch
    deadline are recorded as attempts with unknown usage
    (`usage_details.cancelled=true`, tokens NULL, `billable=False` — no
    fallback token assumptions, so no fabricated cost) via persistence
    scheduled as an isolated background task that can never block or
    extend the analyzer's deadline path. The marker's call count includes
    the attempted call.
  - A single batch can consume dozens of provider calls bounded by
    `GUARD_COGNITIVE_MAX_CALLS` (default 250) and
    `GUARD_COGNITIVE_TIMEOUT_SECONDS` (default 300); stage metrics count
    individual calls, batch metrics come from the marker rows only
    (stages run in parallel — end-to-end latency is never the sum of
    stage durations). A valid-but-unresolved `requires_review` outcome is
    a COMPLETED analysis and records as a successful billable run with
    `cognitive_status='requires_review'` (never an error, never a
    negative in quality metrics). Shadow mode runs BOTH the Universal
    analyzer (`guard_universal`) and the cognitive runtime per batch
    (shadow rows carry `execution_mode='shadow'` for data hygiene; there
    are no shadow-specific dashboards or cost comparisons). Retries are
    NOT counted from chat references — normal subsequent-message batches
    in the same chat are not retries, and no stable batch identity is
    persisted; failed batches (which the worker's fixed 300 s backoff
    re-attempts) are the retryable signal, and no retry-volume metric or
    health rule fabricates one.
- Newsletter Guard V2 (active only under
  `GUARD_NEWSLETTER_ANALYZER_V2_ENABLED`, default off — zero rows in
  flag-off operation) records one billable `guard_newsletter_v2` ledger
  row per actual model call the pinned GuardMyTeen runtime makes
  (batched calls of the owner-approved 10 posts per call): OpenAI
  provider, the configured `GUARD_NEWSLETTER_V2_LLM_MODEL`,
  provider-reported input/output tokens, duration and outcome via a
  passive provider wrapper (calls made before a failed batch stay in
  the ledger). Link image inspections record `media_image` rows (the
  existing vision operation) with `child_user_id` attribution. The
  shared cross-child link cache suppresses repeat fetches of
  eligibility-screened public links (success TTL 7 days, failure 24
  hours) — cache hits make no model or fetch calls. Newsletter content
  is exempt from pseudonymization (no `guard_pseudonymization` rows for
  `@newsletter` chats).
- Identity pseudonymization (Phase 2C, active only under
  `GUARD_IDENTITY_MODE=stable_pseudonymized`, default off — zero rows in
  legacy operation) records one `guard_pseudonymization` ledger row per
  pseudonymization run of the stable WAHA ingestion path (batch chunks
  and the media-derived-text boundary): OpenAI provider, the configured
  `GUARD_PSEUDONYMIZATION_MODEL`, provider-reported input/output tokens,
  duration, and the run outcome in `usage_details`
  (`pseudonymization_status` = `ready` / `review_required` /
  `unresolved`; `derived_text=true` marks the enrichment boundary).
  A non-ready outcome records as `status='error'` with the sanitized
  `failure_code` (never raw content, names or identifiers). `logical_ref`
  is `guard_pseudonymization:<child>:<scope prefix>` where the scope part
  is an HMAC fingerprint (never a raw chat id). Token counts are NULL
  when the provider reports none (missing telemetry, never zero).
- Cognitive taxonomy dimensions are recorded per batch (labels and
  identifiers only — never conversation content, prompts, harm
  descriptions, reasons, evidence ids or generated drafts):
  `cognitive_harm_assessments` (per-harm severity/likelihood correlated
  by situation and harm identity — harm ids are situation-local, and the
  situation is derived from the stage schema's evidence-window enum, so
  repeated harm ids across situations never cross-pair, including when
  one assessment side fails; a failed side records NULL, never a
  fabricated value) plus per-situation identity/reality/communication-
  mode label counts, on the mapped assessments' diagnostics (both rows)
  and the batch marker's `usage_details`. The frozen deterministic
  policy is never recomputed by Echo.

## Prompt-cache telemetry

- Every token call site extracts provider-reported cache usage via
  `extract_cache_usage` (`services/reporting/ai_usage_recorder.py`) —
  OpenAI `prompt_tokens_details.cached_tokens`/`cache_write_tokens`,
  Gemini `cached_content_token_count`, Anthropic-style
  `cache_read_input_tokens`/`cache_creation_input_tokens`. Cached reads
  land in the `cached_tokens` column; cache writes in
  `usage_details.cache_write_tokens`.
- Structured Responses calls (Cognitive stages, Newsletter V2, WAHA/Baileys
  pseudonymization and media-derived text) record cache reads and writes
  from the shared provider. Pseudonymization aggregates every repair
  attempt; an incomplete aggregate stays NULL. Independent default-off
  opt-ins: `GUARD_COGNITIVE_PROMPT_CACHING_ENABLED`,
  `GUARD_NEWSLETTER_V2_PROMPT_CACHING_ENABLED`, and
  `GUARD_PSEUDONYMIZATION_PROMPT_CACHING_ENABLED`. Explicit mode marks the
  unchanged static developer instruction block only; user data follows
  the breakpoint, with no implicit writes or cached-response behavior.
  Probe eligibility, actual read/write cost and Gold behavior before
  enabling; short or varying prefixes may not benefit.
- `GUARD_COGNITIVE_DISABLE_AUTOMATIC_CACHE` (default `false`) opts only the
  Cognitive Analyzer provider into explicit mode with zero breakpoints.
  This suppresses automatic cache writes without changing instructions, input,
  schema or model. The existing explicit static-prefix opt-in takes precedence
  if enabled; newsletter, pseudonymization and judges retain their own policies.
  Rollback: set the new flag to `false`. Monitor reported zero versus NULL
  writes, provider errors, costs and cognitive outcomes after activation.
- `NULL cached_tokens` means the provider reported no cache telemetry —
  distinct from a reported `0` (cache miss). Keep the distinction
  end-to-end; missing telemetry renders N/A in reports, never zero.
- Pricing already applies `cached_input_per_million` /
  `cache_write_per_million` from `pricing.yaml`.
- The `cache_group` column (migration `0077_ai_usage_cache_group`) is a
  dedicated chat-scoped grouping key for call sites whose `logical_ref`
  is not chat-scoped. Guard judges extract `child_user_id`/`chat_id` from
  the serialized analyzer input and record
  `cache_group=guard_{type}_judge:{child}:{chat}` plus `child_user_id`
  while keeping the assessment-level `logical_ref`. Analyzers, the
  incident matcher, and the WFM analyzer use their chat-scoped
  `logical_ref` directly.
- Ops Center rendering of these numbers (hit rates, savings, elapsed
  buckets) is described in `docs/operations/ops-center.md`.

## Prompt-prefix stability (production cost constraint)

- Production analyzers serialize their user payload in stable-prefix
  order: a stable `context` block first (monitored-child configured name
  when available, chat type, timezone), then the chronological messages
  (participant display names or pseudonymous fallback labels as senders,
  with `is_monitored_child` only on the monitored child's messages), then
  the changing window fields (`guard_simple_analyzer.py`,
  `guard_exposure_analyzer.py`; the `{context, messages}` core comes from
  the shared `guard_conversation_payload.py`). Guard judges serialize:
  static analyzer policy, exact serialized analyzer input, then the
  complete analyzer output — `_call()` and `estimate_max_call_cost()` share
  the same serializer.
- Analyzer inputs never serialize internal user IDs or chat JIDs; the judge
  `cache_group` is therefore passed out-of-band (`GuardJudge.evaluate`'
  `child_user_id`/`chat_id` params — the worker supplies the child id;
  legacy pre-natural-names snapshots still parse their embedded ids as a
  fallback). Without a chat id the group degrades to
  `guard_{type}_judge:{child_user_id}` (child-scoped).
- Do not reorder these payload fields casually: provider prompt caches
  key on the request prefix, and reordering breaks the cache and raises
  cost substantially (measured ~92% cache hit for stable prefixes on the
  incentivized tier; a broken prefix can raise cost ~10x).
- Message history edits/enrichment changes legitimately invalidate the
  suffix — that must invalidate the cache rather than reuse stale input.
- `GUARD_PROMPT_CACHING_ENABLED` (default `false`) gates the shared
  static-prefix helpers (`services/prompt_cache.py`): each component
  places ONE explicit breakpoint at the end of its cross-request stable
  prefix, and everything volatile stays after the last breakpoint so it
  is never cache-written. The Security analyzer sends its system prompt
  as a single text content block carrying the breakpoint (user message
  unchanged); the judges split their serialized request into two user
  content blocks at the `,"production_analyzer_input":"` boundary —
  the first (judge system prompt + serialized analyzer policy) ends
  with the breakpoint, and the block texts concatenate byte-for-byte to
  the original request. The Exposure analyzer's static prefix is below
  the provider's 1,024-token minimum cacheable length (provider-probe
  verified: a breakpoint there produces no cache write), and its
  measured conversation-prefix reuse is below the cache-write
  breakeven, so it runs in explicit mode with zero breakpoints — no
  cache writes, no reads, plain uncached input pricing. When the flag
  is off, all components send the original strings with no caching
  options (byte-identical to pre-flag behavior). Eligibility of each
  static prefix was measured with provider probes on gpt-6-luna
  (2026-12-13): Security system prompt 1,165 tokens, Security judge
  static prefix 1,839 tokens, Exposure judge static prefix 1,093 tokens
  (thin margin — re-verify after any prompt-text change), Exposure
  system prompt ineligible. Record:
  `tests/evaluation/guard/STATIC_PREFIX_CACHE_EDD_2026-12-13.md`.
- **Permanent regression requirement (2026-12-11, simplified
  2026-12-13)**: cache benchmarks and experiments must exercise the
  exact production request-building path — variant `P` of
  `scripts/benchmark_guard_cache_structures.py` runs the real
  analyzers/judges with `prompt_caching=True`. Independently
  reconstructed "equivalent" requests must never be used as evidence
  about production behavior (the historical B/C5/C10/D/D10 structure
  arms were removed; their recorded findings live in
  `tests/evaluation/guard/BASELINE.md`). The offline suite enforces
  the production-path shape: the prompt-cache integration tests assert
  each component's request structure and that cached blocks render
  byte-identical prompts to the flag-off request
  (`tests/services/test_prompt_cache_integration.py`). Provider
  reference for the explicit API: minimum cacheable prefix 1,024 tokens
  (GPT-5.6+), reads at 0.1× and writes at 1.25× input price, at most
  four cache writes per request (the latest breakpoints win).
- Prompt-prefix analysis details and measured caveats live in
  `tests/evaluation/guard/BASELINE.md` (historical measurements — do not
  quote them as permanent guarantees).
- Prompt or policy-text changes (e.g. the binary-contract analyzer and
  judge prompt bumps) invalidate cached prefixes **once** at deployment:
  every analyzer request shares the changed system prompt, and judge
  requests embed the analyzer policy, so the first post-deploy requests
  rebuild the caches. One-time, expected — not a prefix-order regression.

## OpenAI incentivized tier (Nov 2026)

- The production OpenAI account runs on the data-sharing incentives
  program (`service_tier=incentivized-tier`): complimentary daily tokens
  in exchange for sharing API traffic with OpenAI — ~10M tokens/day for
  the mini/Luna family (gpt-5.6-luna, gpt-6-luna, Terra,
  `*-mini`/`*-nano`), ~1M tokens/day for the large family (gpt-5.4,
  gpt-4.1, gpt-4o). The request that crosses the daily quota is billed
  entirely at normal rates; usage beyond continues at standard rates.
- Pilot usage fits inside the quotas → invoices ≈ $0. `estimated_cost_usd`
  per event is LIST-PRICE EXPOSURE, not the billed amount. At
  thousands-of-users scale the quotas are irrelevant and list prices
  apply.
- Prompt caching measured at ~92% for gpt-5.6-luna (stable analysis
  prefixes — historical measurement, not a contractual guarantee). Keep
  prompt prefix order stable — reordering breaks the cache and raises
  cost ~10x.
- Product/compliance note: this tier shares API traffic with OpenAI. For
  a minors' product this is a deliberate decision to revisit (OpenAI org
  settings → data controls).

## Modal cost model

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
reference and future GPU-second metering, but are NOT used for current
cost estimation. `processing_seconds` is stored on each event but is NOT
priced separately — that would double-count overhead already baked into
the per-minute rate.
