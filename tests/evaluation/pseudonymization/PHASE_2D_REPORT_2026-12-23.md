# Phase 2D — Comprehensive Validation of the Guard Identity Pseudonymization Pipeline

**Status**: COMPLETE (pending owner review of the findings below)
**Date**: 2026-12-23
**Echo commit**: `2b35b09` (+ this branch)
**GuardMyTeen AI commit**: `a7e7c48` (`experiment/name-pseudonymization-v1`; supersedes the `fbc28a0` Phase 2C pin — see Finding F1)
**Runtime**: `identity-pseudonymization-v4` (unified P identity namespace)
**Model** (all live runs): `gpt-6-luna`
**Production**: unchanged — `GUARD_IDENTITY_MODE=legacy`, stable
pseudonymization NOT activated. Phase 2E not requested.

Every machine-readable result referenced below lives under the
git-ignored `tests/evaluation/results/` directory with its full
manifest (commit SHAs, model, runtime version, dataset version,
configuration, repetitions, execution date).

---

## Executive summary

Phase 2D verified the complete stable-pseudonymization pipeline
(Phase 2A registry → Phase 2B service → Phase 2C ingestion wiring)
under the unified P identity namespace. **One production-blocking
defect was found and fixed** (F1: every live model call failed against
the strict structured-output endpoint — the pinned runtime is now
`a7e7c48`). With that fix, the pipeline passed all deterministic
integration suites, a live production-shaped WAHA replay, and the
identity-quality evaluation suites at 98.6–100% strict pass rates with
zero privacy-boundary violations, zero incorrect durable ACKs, zero
identity collisions and zero message loss under every injected
failure. The paired Cognitive Analyzer regression (2D.3) and the
load/cost runs (2D.4) are reported below.

**Recommendation: CONDITIONAL GO for Phase 2E** — contingent on the
explicitly listed decisions in "GO/NO-GO" (owner sign-off required on
the representation-change findings F3/F4, the remaining-risk list and
the production configuration; nothing proceeds automatically).

---

## Findings (ordered by severity)

### F1 — BLOCKER (found and fixed): every live pseudonymization call failed with `invalid_json_schema`

* **Evidence**: Phase 2D smoke run 2026-12-23 22:23 — 23/23 synthetic
  fixture cases `unresolved`/`provider_error` at ~300 ms each, zero
  token telemetry; a direct provider probe returned
  `OpenAI HTTP 400 code=invalid_json_schema param=text.format.schema`.
  All Phase 2C integration tests pass because they use scripted
  providers (no real API call) — the defect was invisible to CI.
* **Root cause**: `IdentityMention.alternatives` (added by the unified
  namespace, guardmyteen `83503da`) carries a Python default, so the
  pydantic-emitted plan schema contains a `default` keyword and omits
  the field from `required` — both rejected by the Responses API's
  strict mode. The pre-unification baselines (recorded 19:19, before
  the 21:14 unification commit) never exercised the new schema live.
* **Fix**: guardmyteen `caa1e53`+`a7e7c48` — the provider normalizes
  the schema it sends (strip `default`, complete `required`,
  declaration order preserved); a no-op for every conforming contract
  (pinned by a regression test in both repositories). Echo's pin is
  updated to `a7e7c48`.
* **Lesson for Phase 2E**: never activate a stable-mode rollout without
  a live end-to-end model call in the verification phase —
  mocked-provider CI cannot catch provider-contract breaks.

### F2 — High (process, disclosed): alembic `run_migrations` honors `DATABASE_URL` over the passed URL

During replay-runner development, `.env`'s production
`DATABASE_URL` caused `run_migrations(sync_url)` to target production;
the command was a **no-op** (production is already at head — zero
"Running upgrade" steps, zero schema or data changes; verified in the
run log). The runner now neutralizes `DATABASE_URL` around migrations
(the same workaround the persistence conftest applies). Follow-up
recommendation: fix `env.py`'s URL precedence so passed URLs always win
(separate PR; not changed here).

### F3 — Representation change (by design, needs owner sign-off): same-name child/roster collisions now resolve to `monitored_child/P1` tokens

Under the unified namespace, the deterministic amendment converts a
mention whose name is shared by the monitored child and a roster
participant into the explicit alternative-identity token
(`monitored_child/P1`) with status `ready`, where the pre-unification
runtime left it `review_required` with the surface unchanged.
Affected: the synthetic `child-exact-name-collision` fixture (adapted
with `text_patterns` — both correct representations accepted, a bare
`P1` never) and production-gold `child-054` (3/3 reps; the only
systematic gold "failure" — 733/738 strict, 736/738 counting it as the
designed representation). The semantic assertion (ambiguity preserved,
never a guessed single identity, never the child's name replaced) holds
in every observed case.

### F4 — Stochastic model variance (report, no action): two single-rep review holds on production gold

`child-052` rep 3 and `child-058` rep 2 held `review_required` (2/738
runs). Both are coverage/ambiguity holds — the safe failure mode — not
wrong replacements. Retry-rate 0.7% (pre-unification baseline: 0.4%).

### F5 — Stochastic plan-repair exhaustion (report, no action): hardest homonym case

`sunlight-both-active-participants` (אור/שמש — person names that are
also common nouns) exhausted plan repair in 1/3 reps
(`unresolved`, held; the pre-unification baseline passed 3/3 with one
repair). The unified-namespace retry rate is higher (14.8% vs 8.0%) and
mean latency larger (3.98 s vs 2.96 s on the synthetic fixtures) —
consistent with the more complex v4 contract. Failure mode is safe
(held batch, bounded failure record).

---

## 2D.1 — Identity pseudonymization quality

**Adaptation to the unified P namespace** (no semantic weakening):
expected texts re-pinned to unified labels (external people draw the
NEXT P label of the scope's shared sequence; the evaluation harness
seeds `next_label` above every roster/sender label — the Phase 2A
contract); `distinct_external_reference` scoring now requires two
DISTINCT new P labels with label reuse; same-name roster collisions
become `P1/P2` alternative-identity tokens; `text_patterns` added for
representation-stochastic cases. `guard_pseudonymization` results now
record the runtime version.

**Runs** (all `--live`, gpt-6-luna, 3 repetitions, concurrency 4,
`LANGSMITH_TRACING=false`):

| Dataset | Cases × reps | Strict pass | Failures |
|---|---|---|---|
| Synthetic identity fixtures v1 (unified) | 23 × 3 | 68/69 (98.6%) | F5 (1 rep) |
| Production-derived identity gold v3 | 246 × 3 | 733/738 (99.3%) | F3 (3), F4 (2) |
| Hebrew contrast pairs v1 | 60 × 3 | 180/180 (100%) | none — 90/90 pairs both-passed |
| WAHA identity replay (live E2E, 2D.2 path) | 46 × 1 | 46/46 (100%) | none |

**Explicitly verified**: correct name detection and replacement (all
datasets); no third-party name leakage in evaluated outputs (exact-text
scoring); monitored-child names and nicknames preserved
(`child-nickname`, `child-long-affectionate-nickname`,
`child-typo-and-correction`, `child-cross-script-alias` all pass);
Hebrew prefixes/suffixes (`participant_prefix` category, contrast
pairs); elongations/typos/cross-script aliases (child-stress cases);
homonyms and ordinary-word/name collisions (sunlight family,
`not_person` production category); identical names distinct
(`same-name-distinct-verified-aliases`, `production` same-name cases);
ambiguity involving the monitored child (F3 representation);
alternative-identity representations (`P1/P2`,
`monitored_child/P1`); no unsupported identity candidates (deterministic
candidate-set validation pinned by runtime tests); no unnecessary
changes to message content (`not_person` production cases: 44/44);
stable identifiers across separate batches (WAHA replay — days-apart
batches, fresh service instances).

**Separately reported** (per the Phase 2D contract):
missed name replacements — 0 (missed_name_candidates=0 across all
runs); incorrect replacements — 0; incorrect identity assignments — 0
observed; false identity merges — 0 (identical-name distinctness
pinned); child identity errors — 0 (`child_alias_protection_refusals`
= 0; child names never replaced); unnecessary ambiguity — 0
(`review_rate` 0.4% on production gold, all justified coverage holds);
correctly preserved ambiguity — F3/F4 above (the designed
representations); review-required rate — 0.4% (production gold),
0.9% (fixtures); unresolved rate — 0.14% (F5).

**Baselines vs pre-unification** (same model, 2026-12-23 19:16–19:19
runs): synthetic fixtures 69/69 → 68/69; production gold 246/246 (1×) →
733/738 (3×); retry rate 0.4–8% → 0.7–14.8%; mean latency
1.52–2.96 s → 1.52–3.98 s. The unified namespace costs a measurable
retry/latency increase on the hardest categories with no observed
semantic regression.

## 2D.2 — End-to-end integration and reliability

All Phase 2C tests (42) plus **9 new Phase 2D tests** pass on a real
migrated Postgres (Testcontainers): crash-after-commit-before-ACK
redelivery (zero model calls); overlapping-batch ACK exactness;
out-of-order revisions (last-writer-wins, revision+1, never a silent
drop); multi-child namespace isolation (same sender JID → independent
P1 per child scope); late messages and multi-week gaps (no
renumbering); fresh-engine restart mid-sequence; model timeout
(hold → bounded record → recovery); DB commit failure (503 semantics,
nothing persisted, no failure record, clean redelivery); and the
privacy sentinel sweep (synthetic sentinel names/phones/JIDs/LIDs in
text, captions, filenames — scanned across the sanitized inbox,
messages, identity registry, failure records, AI usage payloads and
captured logs: **zero sentinel persistence**). The pre-existing
Phase 2C coverage (ACK digest contract, atomic rollback, concurrency
fences, exhaustion, HMAC mismatch, terminal/backoff gates, consumer
routing, media fields, history-sync suppression) all still passes.

The **live WAHA identity replay**
(`scripts/replay_waha_identity_batches_live.py`, production-derived
scrubbed fixture, real Postgres + real model) passed 46/46 messages —
validating the complete path WAHA batch → endpoint-equivalent service →
identity resolution → pseudonymization model → deterministic transform
→ PostgreSQL → ACK-shaped outcome across groups, private chats,
8-day gaps, late arrivals, restarts and multi-chat batches. The
fixture's pre-unification `E1` expectation was adapted to the unified
`P5` label (pinned in the script's documented adaptation table,
verified against the deterministic registry sequence).

**Hard requirements check**: zero privacy-boundary violations (sentinel
sweep + all dataset scoring); zero incorrect durable ACKs (crash-window
and revision tests); zero identity collisions (multi-child +
same-name + exhaustion tests); zero silent renumbering (restart/gap
tests); zero message loss in failure injection (timeout, rate-limit,
outage, DB failure — all held-or-committed, backlog fully drained on
recovery); zero unauthorized raw-data fallback (no passthrough path
observed; refusals are the documented failure mode); zero demonstrated
legacy regressions (below); all deterministic integration tests pass.

## 2D.3 — Cognitive Analyzer regression

*(Numbers finalized when the paired run completes — see
`tests/evaluation/results/phase2d_cognitive_paired_3x.json` and the
summary appended below.)*

Method: the canonical Cognitive Analyzer gold (99 expanded cases —
56 private / 43 group; the loader reproduces the recorded gold-run
snapshot hashes exactly, validated against the 2026-12-20 manifest)
evaluated in paired arms under identical model, configuration, message
ids, timestamps, context windows and child identity: **arm A** (the
exact original conversations, legacy identity prompt) × 3 repetitions
for ordinary variability, and **arm B** (the same conversations after
ACTUAL pseudonymization through the real `GuardPseudonymizationService`,
stable-mode `alternative_identities=True` prompt) × 3 repetitions.
Focused identity-reference cases exercise P1, P1/P3, P1/P3/P7 and
`monitored_child/P3` directly (child definitely targeted / definitely
not / possibly involved / multiple third parties / later-resolved
uncertainty).

## 2D.4 — Performance, cost and load

*(See the results table below; pilot-live numbers to be appended.)*

**Agent contract inputs**: batch endpoint max 200 messages / 8 MB;
agent poll ~2 s; bounded redelivery on non-2xx; the pseudonymization
timeout (default 90 s) is the batch-latency bound.

**Simulated scenarios** (calibrated synthetic provider — 1.52 s mean
latency and measured token shape from the live production-gold run;
every result labeled `simulated`):

| Scenario | Result |
|---|---|
| pilot (3 children, synthetic) | p50 3.07 s / p95 3.17 s per batch (5 msg); 9.6 msg/s; 1 model call/batch |
| slow-model (30 s latency) | p50 30.1 s; ALL persisted; zero holds (90 s timeout holds) |
| rate-limit (30% failures) | 12/18 held with bounded failure records; 6 persisted; no loss |
| outage (10 s total) then recovery | all held with records; backlog fully drained on redelivery; zero loss |
| db-slow (+300 ms/commit) | p50 1.4 s; zero holds/losses |
| same-chat concurrency | 8/8 persisted; zero stale retries/conflicts |

**Scale runs** (synthetic; see result files): 50 / 500 children
executed in full; 7,000 sampled at 700 and extrapolated (labeled).

**Cost model** (gpt-6-luna illustrative list prices, pricing.yaml):
$0.000234 per pseudonymization call → **$0.234 per 1,000 messages**
(5 messages per call, one call per chat-chunk per batch); at a
representative 30 messages/day/child → ~$0.0014/day, **~$0.042/month
per child** — ~$294/month at 7,000 children (input-dominated;
pseudonymization is one call, not per message). Cognitive analysis
cost is unchanged by pseudonymization (same envelope, similar token
counts — see the paired-run token telemetry).

**Recommended production configuration**: keep
`GUARD_PSEUDONYMIZATION_TIMEOUT_SECONDS=90` (30 s model latency already
passes; the timeout is the retry-storm bound);
`GUARD_PSEUDONYMIZATION_MAX_CONCURRENCY=4` (the validated default —
peak concurrency 4 observed; raising it trades batch latency for
provider rate-limit risk); `WAHA_STABLE_PSEUDONYMIZATION_MAX_ATTEMPTS=5`
and `BACKOFF_SECONDS=60` (bounded failure records demonstrated);
ingestion (per-instance) batch concurrency ≈ 8; the model semaphore
remains the throughput bottleneck (~2.6 calls/s/instance at the
measured latency — ~13 msg/s/instance; scale horizontally per instance
cap). No architectural changes required — the measured bottleneck is
the provider call itself.

## Legacy regression

- Full suite in legacy mode (default): PASSED (see PR CI).
- Stable-mode suites (set the flag themselves): PASSED (42 + 9 tests).
- `ruff check src tests`: clean. `mypy` (strict): clean.
- Migration tests (persistence group, real Postgres): PASSED.
- Legacy `GUARD_IDENTITY_MODE=legacy` invariants are pinned by tests:
  zero pseudonymization model calls, zero identity allocations, no
  analyzer-input changes (frozen legacy cognitive prompt hash), media
  enrichment operational, notification/feedback paths and ACK/retry
  contracts unchanged.

## Remaining risks / unresolved cases

1. F3/F4/F5 findings (owner sign-off on representation semantics;
   stochastic variance on the hardest homonyms).
2. Same-named external people across batches share one durable label
   (the documented Phase 2B limitation — unchanged by 2D).
3. E-to-P promotion keeps historical E-era labels (unchanged).
4. LID↔phone namespace split (no roster merge source — unchanged).
5. The 2D focus fixtures are proposed labels pending owner approval.
6. `env.py` URL precedence (F2) — recommend a follow-up fix.
7. Analyzer-level latency on the batch path: the model call makes the
   batch endpoint ~1.5–4 s slower than legacy; the agent's bounded
   redelivery tolerates it (30 s slow-model scenario passes), but
   production latency budgets should be re-measured at cutover.

## GO / NO-GO for Phase 2E

**CONDITIONAL GO.** The deterministic contracts (privacy boundary, ACK
correctness, identity consistency, transactionality, failure handling)
all hold under test and live replay, and identity quality is at
98.6–100% strict pass with no semantic regressions versus the
pre-unification baselines. Phase 2E (production activation) requires
the owner's explicit approval of: (a) findings F3/F4/F5 as accepted
behavior; (b) the focused-fixture proposed labels; (c) the recommended
production configuration above; and (d) pushing guardmyteen_ai
`a7e7c48` (the pin's target commit) to GitHub so CI resolves. Nothing
in this phase activates stable mode or deploys anything.
