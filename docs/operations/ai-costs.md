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
  explicit-breakpoint utility `build_cacheable_content`
  (`services/prompt_cache.py`): it splits the serialized production JSON
  at stable message-array boundaries — after the stable metadata
  prefix, after every completed batch of 10 messages (including a final
  exact batch), and after the last message before the changing window
  suffix — into OpenAI text content blocks with explicit
  `prompt_cache_breakpoint` annotations, reproducing the original JSON
  byte-for-byte on concatenation. All four Guard components (Security
  and Exposure analyzers and judges) derive their breakpoints from the
  single shared `message_boundary_offsets` computation; the judge uses a
  component-specific adapter that maps those embedded-input boundaries
  through JSON-escape-preserving offsets because its payload embeds the
  analyzer input as a serialized JSON string. When the flag is off,
  all components send the original string with no caching options
  (byte-identical to pre-flag behavior).
- **Permanent regression requirement (2026-12-11)**: cache benchmarks
  and experiments must exercise the exact production request-building
  path — variant `P` of `scripts/benchmark_guard_cache_structures.py`
  runs the real analyzers/judges with `prompt_caching=True`, and the
  quality script's `D10P` arm routes through
  `build_cacheable_content` / `_judge_cacheable_content`.
  Independently reconstructed "equivalent" requests are experimental
  arms only and must never be used as evidence about production
  behavior. The offline suite enforces this: the prompt-cache
  integration tests assert that the blocks each production component
  sends are byte-identical to the shared utility's output
  (`tests/services/test_prompt_cache_integration.py`
  `TestProductionPathUnity`). Provider reference for the explicit API:
  minimum cacheable prefix 1,024 tokens (GPT-5.6+), reads at 0.1× and
  writes at 1.25× input price, at most four cache writes per request
  (the latest breakpoints win) — so incremental growth writes only the
  newest batch delta.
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
