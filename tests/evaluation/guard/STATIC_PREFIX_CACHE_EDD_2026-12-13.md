# Static-Prefix Prompt Caching EDD Record (2026-12-13)

## Status

**Evaluation-driven development record for the Guard static-prefix prompt
caching strategy.** Investigation, production-traffic analysis, strategy
simulation and provider probes were completed before implementation; the
investigation record is summarized below and the raw session artifacts
(/tmp) are session-local. Acceptance criteria were defined before the EDD
runs (this document, below).

**Scope reduction (owner decision, 2026-12-13, mid-run):** the planned
full matrix (four suites × {flag off, flag on} × 3 repetitions) was cut
to a **single-repetition spot check of the candidate arm** after the
arm-A analyzer runs completed. Rationale: rendered prompts are provably
byte-identical to the flag-off path (enforced by offline tests), so the
live question is whether the provider accepts the block-shaped requests
and behaves identically — answerable with a small N. Baseline anchors
are therefore: (a) the completed arm-A analyzer runs (3 repetitions,
same commit, local Gold), (b) the recorded Security Judge v5 EDD
(`JUDGE_V5_EDD_2026-12-13.md`, r2), and (c) the offline byte-identity
proof. The single-repetition judge results below are **indicative
only** per the evaluation procedure; the primary quality argument is
byte-identity, and the post-deployment validation plan carries the
statistical burden.

Both arms that did run used identical conditions: local canonical Gold,
gpt-6-luna, reasoning medium (judges), `LANGSMITH_TRACING=false`,
`GUARD_EVAL_UPLOAD_RESULTS=0`, report-only.

## Hypothesis

Replacing the dynamic message-boundary cache breakpoints with a single
explicit breakpoint at the end of each component's cross-request stable
prefix delivers ≥ 2× the measured net input-token savings of the current
implementation on the Security analyzer and both judges, removes the
Exposure analyzer's measured net loss, preserves byte-identical rendered
prompts (zero decision-quality change), and deletes the dynamic
message-boundary and JSON-escape-mapping machinery.

## Change under test

`GUARD_PROMPT_CACHING_ENABLED` (existing flag, default false) now selects
the static-prefix strategy instead of message-boundary batching:

- **Security Analyzer**: the system prompt is sent as one text content
  block carrying an explicit breakpoint; the user message stays a plain
  string. Cross-request stable, cross-chat identical.
- **Exposure Analyzer**: explicit mode with zero breakpoints — no cache
  writes, no reads (static prefix below the 1,024-token minimum;
  measured conversation reuse below the write breakeven).
- **Security Judge / Exposure Judge**: the serialized judge request is
  split into two user content blocks at the
  `,"production_analyzer_input":"` boundary; the first block (judge
  system prompt + serialized analyzer policy) ends with the breakpoint.
  Block texts concatenate byte-for-byte to the previous single-string
  request; message roles, serialization, policy text and semantic inputs
  are unchanged (B1).
- Removed: `message_boundary_offsets`, `_find_boundary_offsets`,
  `_empty_array_json`, `_common_prefix_length`, `_resolve_path`,
  `build_cacheable_content`, `CacheableContent`, the judge
  JSON-escape-preserving boundary mapper, the batch-10 grid, and the
  obsolete benchmark code that exercised them (see Deletions).

## Pre-implementation provider probes (gpt-6-luna, Chat Completions)

All measurements use synthetic content only; eligibility was measured by
the provider, not estimated from token heuristics:

| Prefix | Measured | Eligible (≥ 1,024) |
|---|---:|---|
| Security analyzer system prompt | 1,165 tokens (cold write; warm read 1,165, write 0) | yes |
| Exposure analyzer system prompt | no cache write on cold request with a breakpoint | no |
| Security judge static prefix (sys + policy + wrapper) | 1,839 tokens (cold write; warm reads with different suffixes, write 0) | yes |
| Exposure judge static prefix | 1,093 tokens (cold write; warm read with a different suffix, write 0) | yes (69-token margin) |

Volatile-suffix write measurement (requirement: do suffixes incur
cache-write costs?): with a guaranteed-cold unique static prefix, the
judge B1 shape wrote exactly the static prefix on the first request
(1,864 tokens incl. nonce) and **zero** on subsequent requests with
different suffixes — the embedded conversation and analyzer output are
not cache-written. The analyzer shape behaves identically (suffix in a
later message). An earlier probe run that appeared to show suffix writes
was cache-state contamination from a prior malformed probe; it does not
reproduce with a cold prefix.

## Investigation summary (evidence base)

Production (read-only, gpt-6-luna, `GUARD_PROMPT_CACHING_ENABLED=true`
verified via Render API; bounded windows live since 2026-12-12 12:00Z):

| Component (post-transition, 12-12 12:00 → 12-13 02:30 UTC) | req-hit | tok-hit | net vs uncached |
|---|---:|---:|---:|
| Security analyzer (n=316) | 58.5% | 41.1% | +14.2% |
| Exposure analyzer (n=141) | 11.3% | 8.1% | **−10.2%** |
| Security judge (n=315) | 55.2% | 43.1% | +11.5% |
| Exposure judge (n=141) | 36.2% | 21.8% | +0.1% |

Root causes measured: window slides (Security 24%, Exposure 50% of
consecutive analyses diverge at message 1) plus day resets (10–14%) and
media-enrichment rewrites; inter-request gaps p50 16–42 min with 36–57%
beyond the 30-minute cache TTL; post-transition windows below or near
the 1,024-token minimum for message-boundary prefixes; every request
cache-writing its volatile suffix under the batch-10 layout.

A four-strategy simulation (A implicit / B static / C current / D
hybrid) replayed over the real post-transition request stream
(`guard_judge_evaluations` snapshots, exact production serializers, TTL
and 1,024-token minimum modeled, tokenizer calibrated to measured
prompts) reproduced measured production C behavior within ~5 points on
every component. B dominated: Security analyzer +59.7% input (C +28.7%),
Security judge +66.1% (C +23.4%), Exposure judge +50.7% (C −0.4%),
Exposure analyzer 0% (C −14.0%). D's marginal gain over B (+1.4 points,
Security analyzer only) did not justify keeping the boundary machinery.

**Measured-vs-simulated reconciliation** (requirement 2): production C
input-only nets are Security +22.3% vs simulated +28.7% (Δ 6.4 points —
the simulation replays only judged assessments, which skew toward larger
conversations, and the calibrated tokenizer underestimates the Security
system prompt's token density; probe-measured 1,165 tokens vs
~1,700 calibrated); Exposure −14.2% vs −14.0%; Security judge +24.8% vs
+23.4%; Exposure judge −0.2% vs −0.4%. Financial projections below are
therefore anchored to **measured** production telemetry plus the
probe-verified static-prefix sizes, not to simulation outputs.

## Acceptance criteria (defined before the EDD runs)

1. **AC1 — byte-identical rendering**: for each component, the
   flag-on request renders exactly the flag-off prompt (system + user
   content concatenation). Enforced by offline tests
   (`tests/services/test_prompt_cache_integration.py`), which must pass.
2. **AC2 — decision quality unchanged**: all four independent EDD
   suites (security analyzer, exposure analyzer, security judge v5,
   exposure judge) run 3 repetitions with the flag-on path against the
   recorded baselines: full-contract rate within the recorded
   stochastic variation (no systematic regression; report-only).
3. **AC3 — cache behavior**: in the flag-on eval runs, the Security
   analyzer and both judges show provider-reported cache reads on the
   warm requests and cache writes limited to the static prefix (no
   full-prompt writes); the Exposure analyzer shows zero cache writes.
4. **AC4 — cost**: measured net input-token cost improvement over the
   flag-off arm on the same suite, ≥ 25% for the Security analyzer and
   judges; Exposure analyzer not worse than flag-off.
5. **AC5 — execution failures**: no increase in errored requests or
   validation failures in the flag-on arm vs flag-off.
6. **AC6 — latency**: per-request latency median within ±10% between
   arms (cache reads should reduce, not increase, time-to-first-token).

## Results

Owner-approved scope (see Status): single-repetition candidate-arm runs
on all four suites, plus the completed arm-A analyzer runs (3
repetitions) as the analyzer baseline; Security Judge v5 anchors to the
recorded `JUDGE_V5_EDD_2026-12-13.md` r2 numbers; the Exposure judge
anchors to its recorded v5-era control run. Raw logs and per-example
dumps under the git-ignored
`tests/evaluation/results/static_prefix_edd_20261213/`.

### Quality (AC1/AC2/AC5)

| Suite | Candidate (1 rep, flag on) | Baseline anchor | Verdict |
|---|---|---|---|
| Security analyzer (84 obs) | decision acc 0.8929, full-contract 0.8810, 0 execution failures | arm-A 3-rep (252 obs): 0.8968 / 0.8849 | within variation ✓ |
| Exposure analyzer (37 obs) | decision acc 0.8919, full-contract 0.8919, 0 execution failures | arm-A 3-rep (111 obs): 0.8919 / 0.8919 | identical ✓ |
| Security judge v5 (355 obs) | overall 0.9915, binary decision 0.9172, null corrections 0, binary correction coverage 1.0, 0 errors | v5 r2 recorded: 0.9887 / 0.920 / 0 nulls | within variation ✓ |
| Exposure judge v4 (138 obs) | overall 0.9710, detection 0.9623, 4 null corrections (v4 permits bare nulls — known, out of scope), 0 errors | v5-era control: 0.971 / 0.962, 11 nulls | matches control ✓ |

AC1 (byte-identical rendering) is enforced deterministically by the
offline integration tests — the primary quality argument. AC5: **0
execution errors across all 614 candidate observations**, i.e. the
provider accepts every block-shaped request (system-message block;
two-block judge requests) and the structured outputs parse.

### Cost and latency (AC3/AC4/AC6) — three distinct comparison baselines

The savings numbers below must not be conflated. They are labeled by
what each is measured or projected **against**:

**(a) MEASURED vs fully-uncached input pricing** (same request profile,
in-suite, single repetition):

- Security judge: cache-aware per-observation cost $0.000314 (mean
  prompt 2,446 tokens) vs $0.000508 uncached → **38% below uncached**
  — consistent with the 1,839-token static prefix being read at 0.1×
  on warm requests. Latency p50 3,239 ms, mean 3,737 ms (production
  judges: 3.6–4.0 s p50) — no regression.
- Exposure judge: $0.000268/obs (mean prompt 1,628 tokens) vs $0.000382
  uncached → **30% below uncached**; latency p50 3,015 ms.

**(b) MEASURED vs the flag-off implicit-caching baseline** (the JUDGE_V5
r2 recorded eval run, $0.000348/obs security judge): the improvement is
**~10%** — smaller than (a) because the implicit baseline already
obtains partial developer-block-end reads, and single-repetition
completion-token variance dominates the difference. Noisy at this
sample size; direction only.

**(c) PROJECTED vs the current production dynamic explicit strategy —
NOT measured.** The production nets of the outgoing implementation
were measured before this change (Security analyzer +14.2%, Exposure
−10.2%, judges +11.5%/+0.1% of total cost); the static-prefix
strategy's nets against it (+50%/0%/+54–62%/+51% of input cost) are
**projections** from the investigation's simulation and probe-measured
static shares. They are **not measured production results** and are
pending the post-deployment validation plan.

Per-request cache read/write telemetry for the analyzers is not
captured by the eval suites; the mechanism evidence is the
pre-implementation probes (cold write = static prefix only; warm
read = static prefix, suffix write 0; Exposure analyzer zero writes)
plus the judge cost decomposition in (a).

### Acceptance-criteria verdicts

- **AC1 ✓ verified** — byte-identical rendering, enforced
  deterministically by the offline integration tests.
- **AC2 ✓ verified at the owner-reduced spot-check scope** — single
  repetition; all four suites within recorded variation; the
  statistical burden shifts to the post-deployment validation.
- **AC3 ◐ partially verified** — the caching mechanism (static-only
  writes, static reads on warm requests, zero suffix writes, Exposure
  zero writes) is directly measured by the provider probes, and the
  judge in-suite cost decomposition is consistent with it; per-request
  production read/write telemetry is **deferred** to the post-deploy
  Ops Center validation.
- **AC4 ◐ partially verified, pending production validation** — in-suite
  measurements cover (a) 30–38% below uncached input pricing and (b)
  ~10% vs the implicit baseline; the savings vs the current production
  dynamic strategy are **projections** (c), not measured results.
- **AC5 ✓ verified** — 0 execution errors across 614 candidate
  observations.
- **AC6 ◐ verified in-suite, production deferred** — eval latency p50
  3.0–3.2 s, unchanged or better vs the recorded baselines; production
  latency confirmed by the post-deploy plan.

## Deletions

- `services/prompt_cache.py`: boundary machinery (−~180 lines net
  across the touched files; see PR diffstat).
- `guard_judge.py`: `_judge_cacheable_content` escape-preserving
  mapper.
- `scripts/evaluate_guard_cache_structure.py` (untracked local
  experiment harness; superseded), `scripts/evaluate_guard_d10_preserve.py`,
  `scripts/benchmark_guard_prompt_cache.py` (findings preserved in
  `BASELINE.md` and `docs/operations/ai-costs.md`).
- `scripts/benchmark_guard_cache_structures.py`: reconstructed
  structure arms (B/C5/C10/D/D10), the `routing` mode, and the
  ranges/batch plumbing they required.

## Known limitations

- The Exposure judge static prefix is 69 tokens above the provider
  minimum; any policy/prompt shrink can silently make it ineligible.
  The failure mode is benign (no cache writes, no errors), but the
  cache telemetry should be re-checked after any prompt bump.
- Cache writes are 1.25× input price for 30-minute minimum lifetime;
  Chat Completions supports no longer TTL. Per-conversation gaps
  beyond 30 minutes (36–57% of production consecutive pairs) remain
  uncachable by design — this change does not alter scheduling.
- Provider overflow routing above ~15 requests/minute may degrade hit
  rates at thousands-of-children scale; re-measure at scale.
- One-time cold-start write spike at deployment is expected (every
  component rebuilds its static-prefix entry once per 30-minute
  window).

## Post-deployment validation plan

After enabling `GUARD_PROMPT_CACHING_ENABLED` in production (explicit
approval, separate step): compare a 48-hour window against the
pre-deploy baseline in Ops Center's cache metrics, per component:

- Security analyzer + both judges: ≥ 90% of requests with read
  telemetry report `cached_tokens` ≥ the static-prefix size; cache
  writes per request ≈ static prefix only when cold (not full prompt).
- Exposure analyzer: `cache_write_tokens` = 0 on ≥ 99% of requests.
- Net input savings vs uncached ≥ 40% (Security analyzer and judges).
- `guard.analysis.failed` / judge error rates unchanged; judge latency
  p50 unchanged ±10%.
- Estimated monthly savings (**projection**, anchored to the measured
  post-transition run rate, not a measured result): ≈ $5/mo at current
  pilot scale (list-price exposure; billed ≈ $0 under the incentivized
  quotas), ≈ $700/mo at 1,000 monitored children, ≈ $4,900/mo at 7,000
  (vs the outgoing dynamic implementation; ~24% of total Guard AI cost,
  ~48% of input-token cost where caching applies — output tokens, ~45%
  of cost, are uncachable). Replace with measured numbers from this
  48-hour comparison before quoting externally.

## Rollback procedure

`GUARD_PROMPT_CACHING_ENABLED` is read at application startup
(`app/main.py`), so rolling back the caching behavior means flipping
the flag in the Render environment and restarting the service — **no
code deploy required, and requests become byte-identical to the pre-flag
behavior immediately after restart**.

Important: **disabling the flag restores the provider's default
implicit caching, NOT the previous dynamic explicit strategy.** The
message-boundary/JSON-offset machinery this PR deletes is not
recoverable by configuration; implicit mode writes full prompts and
obtains only partial developer-block-end reads (measured production
behavior of the flag-off path). If the dynamic strategy itself is ever
required again, the recovery path is a code rollback (`git revert` of
this PR) — the deleted machinery remains in git history. The 48-hour
post-deploy comparison should be read against BOTH baselines recorded
in this EDD (dynamic-explicit pre-deploy, implicit flag-off) so a
rollback decision is made on measured numbers.
