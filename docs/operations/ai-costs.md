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
  `cognitive`, default off) are multi-call: one `guard_cognitive` ledger
  row per batch carries the aggregated input/output tokens, per-stage
  call counts, runtime status and failure codes (`usage_details`) — a
  single batch can consume dozens of provider calls bounded by
  `GUARD_COGNITIVE_MAX_CALLS` (default 250) and `GUARD_COGNITIVE_TIMEOUT_SECONDS`
  (default 300). A valid-but-unresolved `requires_review` outcome is a
  COMPLETED analysis and records as a successful billable run with
  `cognitive_status='requires_review'` (never an error, never a negative
  in quality metrics). Shadow mode runs BOTH the Universal analyzer
  (`guard_universal`) and the cognitive runtime per batch. The
  `guardmyteen_ai` package transport (raw Responses API via its own
  httpx client) does not report cached-token telemetry — `cached_tokens`
  stays NULL for `guard_cognitive` rows (missing telemetry, not zero).

## Prompt-cache telemetry

- Every token call site extracts provider-reported cache usage via
  `extract_cache_usage` (`services/reporting/ai_usage_recorder.py`) —
  OpenAI `prompt_tokens_details.cached_tokens`/`cache_write_tokens`,
  Gemini `cached_content_token_count`, Anthropic-style
  `cache_read_input_tokens`/`cache_creation_input_tokens`. Cached reads
  land in the `cached_tokens` column; cache writes in
  `usage_details.cache_write_tokens`.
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
