# Phase 2D — Comprehensive Validation of the Guard Identity Pseudonymization Pipeline

**Status**: COMPLETE (owner review of the listed findings pending)
**Date**: 2026-12-23/24
**Echo commit**: `2b35b09` → this branch (`32268d2`+)
**GuardMyTeen AI commit**: `a7e7c487c7613f6c21d58f0fdf7a3999c80b7187`
(`experiment/name-pseudonymization-v1`, pushed; supersedes the `fbc28a0`
Phase 2C pin — Finding F1)
**Runtime**: `identity-pseudonymization-v4` (unified P identity namespace)
**Model** (all live runs): `gpt-6-luna`
**CI**: `Test (Python 3.13)` — PASS on the review-fix commit (fresh
GitHub dependency resolution verified; the pin was also installed
from the remote into a clean local target)
**Production**: unchanged — `GUARD_IDENTITY_MODE=legacy`, stable
pseudonymization NOT activated. Phase 2E not requested; nothing
proceeds automatically.

Every machine-readable result lives under the git-ignored
`tests/evaluation/results/` directory (`phase2d_*.json`) with its full
manifest (commit SHAs, model, runtime version, dataset version,
configuration, repetitions, execution date). **Measured** versus
**simulated/extrapolated** is labeled throughout.

---

## Executive summary

Phase 2D verified the complete stable-pseudonymization pipeline
(Phase 2A registry → Phase 2B service → Phase 2C ingestion wiring)
under the unified P identity namespace, including the owner-review
follow-ups. **One production-blocking defect was found and fixed**
(F1: every live model call failed against the strict structured-output
endpoint). With that fix: identity quality 98.6–100% strict pass with
zero privacy-boundary violations; all deterministic integration and
real-HTTP transport suites pass; the live production-shaped WAHA
replay passes 46/46; the paired Cognitive Analyzer regression shows
**decision-level impact within ordinary model variability** (A-vs-B
agreement 0.939 vs original-to-original 0.945), with the material
risk being the **pseudonymization hold rate** (operational, not
semantic) — bounded near zero in the production-faithful shapes
(rostered batches: live replay 0/46 held) and 17.8–21.9% in the
paired evaluation's deliberately roster-less shape (see 2D.3).

**Recommendation: CONDITIONAL GO for Phase 2E** — see "GO/NO-GO".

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
  (pinned by regression tests in both repositories). Echo's pin is
  `a7e7c487c7613f6c21d58f0fdf7a3999c80b7187` (CI-verified from the
  remote; an earlier draft of this PR pinned a mistyped SHA — caught
  by CI `upload-pack: not our ref`, corrected, re-verified).
* **Lesson for Phase 2E**: never activate a stable-mode rollout
  without a live end-to-end model call in the verification phase —
  mocked-provider CI cannot catch provider-contract breaks.

### F2 — High (root cause FIXED and regression-tested): alembic env.py URL precedence

During replay-runner development, `.env`'s production `DATABASE_URL`
silently overrode the explicitly passed testcontainer URL inside
`run_migrations` (env.py overrode the config URL whenever the env var
existed). The command was a **verified no-op** (production already at
head — zero "Running upgrade" steps, zero schema or data changes;
confirmed in the run log), but the class of bug was unacceptable.
**Fix (root cause)**: `run_migrations` now hands the URL through
`config.attributes`, which env.py prefers over `DATABASE_URL`
(`src/echo_v2/persistence/db.py`, `alembic/env.py`); regression tests
pin that a production-shaped conflicting `DATABASE_URL` can never
redirect a passed test URL. **Fail-closed guards**:
`assert_local_database` (localhost-only unless an explicit operator
override) is wired into the replay and load runners. Follow-up
recommendation (unchanged, separate PR if desired): the `alembic` CLI
path still prefers `DATABASE_URL` — acceptable for production
deploys, documented.

### F3 — Representation change (OWNER APPROVED): alternative-identity tokens

The owner explicitly approved the representations `P1/P3`,
`P1/P3/P7` and `monitored_child/P3` as correct ambiguity
representations. Re-pinned with documented versioning:
* Echo `identity_fixtures_v1.json` — the note records the approval;
  `child-exact-name-collision` uses `text_patterns` (both correct
  representations accepted; a single guessed identity never passes).
* The private production gold's `child-054` — re-pinned to the token
  form (`monitored_child/P1`) with a documented
  `phase_2d_approved_representations` provenance note; re-run live
  3/3 PASS. With the approval applied, production gold v3 scores
  **736/738 (99.5%)** across 3 repetitions (previously 733/738
  counting child-054's representation as a failure).
* A single-identity assignment for an ambiguous mention is never
  accepted; the deterministic candidate-set validation is unchanged.

### F4 — Stochastic model variance (report, no action)

Two single-rep review holds on production gold (`child-052` rep 3,
`child-058` rep 2 of 738 runs) — the safe failure mode. Retry-rate
0.7% (pre-unification 0.4%).

### F5 — Stochastic plan-repair exhaustion (report, no action)

`sunlight-both-active-participants` (אור/שמש homonyms) exhausted plan
repair in 1/3 reps (`unresolved`, held). Unified-namespace retry rate
is higher (14.8% vs 8.0%) and latency larger on the hardest
categories; failure mode safe.

### F6 — Focused-fixture diagnostic: analyzer `unresolved` on the child-targeted focus case

`FOCUS01_CHILD_TARGET` fails systematically (4/4 runs) at the
analyzer's harm-identification stage (`invalid harm identification`)
— an analyzer-side technical failure on this synthetic case, NOT a
pseudonymization effect (arm-B input only). The case is a proposed
diagnostic label; it needs owner refinement. All other focus cases
pass 3/3 (see 2D.3).

---

## 2D.1 — Identity pseudonymization quality

**Adaptation to the unified P namespace** (no semantic weakening):
expected texts re-pinned to unified labels (external people draw the
NEXT P label of the scope's shared sequence; the evaluation harness
seeds `next_label` above every roster/sender label — the Phase 2A
contract); `distinct_external_reference` scoring requires two DISTINCT
new P labels with label reuse; same-name roster collisions become
`P1/P2` tokens; `text_patterns` for representation-stochastic cases;
results record the runtime version. Owner-approved ambiguity
representations (F3) applied.

**Runs** (all `--live`, gpt-6-luna, 3 repetitions, concurrency 4,
`LANGSMITH_TRACING=false`):

| Dataset | Cases × reps | Strict pass | Failures |
|---|---|---|---|
| Synthetic identity fixtures v1 (unified) | 23 × 3 | 68/69 (98.6%) | F5 (1 rep) |
| Production-derived identity gold v3 | 246 × 3 | **736/738 (99.5%)** | F4 (2 stochastic reps) — child-054 now passes 3/3 under the approved representation |
| Hebrew contrast pairs v1 | 60 × 3 | 180/180 (100%) | none — 90/90 pairs both-passed |
| WAHA identity replay (live E2E, 2D.2 path) | 46 × 1 | 46/46 (100%) | none |

**Explicitly verified**: correct name detection and replacement; no
third-party name leakage in evaluated outputs (exact-text scoring);
monitored-child names and nicknames preserved; Hebrew prefixes and
suffixes; elongated names, typos and cross-script aliases; homonyms
and ordinary words that resemble names; multiple participants with
identical names; ambiguity involving the monitored child (the
approved token representation); correct alternative-identity
representations (`P1/P2`, `monitored_child/P1`); no unsupported
identity candidates (deterministic candidate-set validation);
no unnecessary changes to message content; stable identifiers across
separate batches (replay: days-apart batches, fresh instances,
restarts).

**Separately reported**: missed name replacements — 0
(`missed_name_candidates` 0 everywhere); incorrect replacements — 0;
incorrect identity assignments — 0 observed; false identity merges —
0; child identity errors — 0 (`child_alias_protection_refusals` 0,
child names never replaced); unnecessary ambiguity — 0 (review rate
0.4% production gold / 0.9% fixtures, all justified coverage holds);
correctly preserved ambiguity — the F3 token representations and the
2 remaining review holds; review-required rate — 0.4% (gold), 0.9%
(fixtures); unresolved rate — 0.14% (fixtures).

**Versus pre-unification baselines** (same model, 2026-12-23
19:16–19:19): fixtures 69/69 → 68/69; gold 246/246 (1×) → 736/738
(3×, with F3 approved); retry rate 0.4–8% → 0.7–14.8%; mean latency
1.52–2.96 s → 1.52–3.98 s. The unified namespace costs a measurable
retry/latency increase on the hardest categories; no semantic
regression.

## 2D.2 — End-to-end integration and reliability

All Phase 2C tests (33) plus the Phase 2D suites pass on a real
migrated Postgres (Testcontainers): the 9 orchestrator-level tests
(crash-after-commit-before-ACK redelivery; overlapping-batch ACK
exactness; out-of-order revisions (last-writer-wins, revision+1);
multi-child namespace isolation; late messages and multi-week gaps;
fresh-engine restart; model timeout → bounded record → recovery; DB
commit failure → 503 semantics → clean redelivery; privacy sentinel
sweep across all durable stores) AND the **real-HTTP transport
suite** (`tests/persistence/test_waha_stable_http.py`, review
follow-up): the actual `build_waha_router` over ASGI transport with
the REAL orchestrator on real Postgres —

* exact-ACK redelivery over HTTP (duplicates ACKed verbatim, zero
  model calls);
* **true partial ACK**: a mixed-chat batch where one chat's chunk
  fails and another succeeds → 200 whose ACK list carries exactly the
  healthy chat's message; the failed chat's message never ACKed,
  absent from the inbox, held behind a bounded failure record; the
  agent's retry of only the unacked triple commits after recovery;
* total outage → 503 with zero ACKs → recovery (backoff-gate elapse)
  → full backlog drain, zero message loss;
* concurrent HTTP posts with overlapping messages → exactly-once
  commits, no duplicate registry labels;
* the timeout-ladder compatibility contract (below).

**Agent timeout compatibility** (verified vs unknown, stated
honestly): Echo-side constants are verified — model timeout 90 s
(`GUARD_PSEUDONYMIZATION_TIMEOUT_SECONDS`), the measured slow-model
scenario (30 s) fits strictly inside it, and redelivery is bounded
(attempts ≤ 5, backoff 60 s base). The **actual WAHA agent's HTTP
client timeout is NOT verifiable from this repository** (the agent
code lives in the UpCloud lab repo, not on this machine) — recorded
as UNKNOWN. **Phase 2E precondition**: verify in the lab repo that
the agent's batch HTTP timeout exceeds 90 s (recommend ≥ 120 s);
the endpoint's own behavior under slow models is verified safe
(hold-or-commit, idempotent redelivery).

The **live WAHA identity replay**
(`scripts/replay_waha_identity_batches_live.py`) passed 46/46 — the
complete path (endpoint-equivalent service → identity resolution →
model → deterministic transform → PostgreSQL → ACK) across groups,
private chats, 8-day gaps, late arrivals, restarts and multi-chat
batches. The fixture's pre-unification `E1` expectation maps to the
unified `P5` (pinned adaptation table, verified against the
deterministic registry sequence).

**Hard requirements**: zero privacy-boundary violations (sentinel
sweep + all dataset scoring); zero incorrect durable ACKs (crash-window,
revision and HTTP partial-ACK tests); zero identity collisions; zero
silent renumbering; zero message loss under every injected failure
(timeout, rate-limit, outage, DB failure — all held-or-committed,
backlogs fully drained); zero unauthorized raw-data fallback; zero
demonstrated legacy regressions; all deterministic integration tests
pass.

## 2D.3 — Cognitive Analyzer regression (COMPLETE)

**Method**: the canonical cognitive gold (99 expanded cases — 56
private / 43 group; the loader reproduces the recorded gold-run
snapshot hashes exactly, validated against the 2026-12-20 manifest)
evaluated in paired arms under identical model, configuration,
message ids, timestamps, context windows and child identity:
**arm A** (exact original conversations, legacy identity prompt) ×
3 and **arm B** (the same conversations after ACTUAL
pseudonymization through the real `GuardPseudonymizationService`,
stable-mode `alternative_identities=True`) × 3. 594 analyzer runs +
297 pseudonymization runs, 1.1 h wall (gpt-6-luna). **61/99 cases
underwent meaningful pseudonymization** (texts actually changed;
154/297 arm-B runs).

**Headline results** (per arm; conditional recall = among
successfully analyzed cases; **effective recall = end-to-end, with
held/unresolved positives kept in the denominator**):

| Metric | A: original | B: pseudonymized |
|---|---|---|
| TP / TN / FP / FN | 95 / 149 / 3 / 25 | 75 / 115 / 3 / 23 |
| Precision | 0.969 | 0.962 |
| Recall (conditional) | 0.792 | 0.765 |
| **Recall (effective)** | **0.720** | **0.568** |
| Pseudonymization-held runs | — | 65 (29 on positive cases) |
| Analyzer-unresolved runs | 25 (12 positive) | 16 (5 positive) |
| Required-evidence accuracy | 0.824 | 0.824 |

By channel: **private** — A: TP 68/TN 69/FP 0/FN 13, precision 1.0,
recall_eff 0.782; B: TP 52/TN 56/FP 0/FN 15, precision 1.0,
recall_eff 0.598 (32 held, 17 positive). **group** — A: TP 27/TN
80/FP 3/FN 12, precision 0.9, recall_eff 0.60; B: TP 23/TN 59/FP
3/FN 8, precision 0.885, recall_eff 0.511 (33 held, 12 positive).

**Variability baseline (the decisive comparison)**: original-to-
original decision agreement **0.945** (91 cases with ≥2 A reps);
A-vs-B decision agreement **0.939** — the decision-level impact of
pseudonymization is **within ordinary model stochasticity**.
Transitions: TP→TP 70, TN→TN 112, FN→FN 18, FP→FP 1, FP→TN 2,
TN→FP 2, FN→TP 4, TP→FN 5. Evidence accuracy identical (0.824).

**Material-regression analysis (every one inspected)**:

1. **Lost positive alerts (15 case-level, end-to-end)**: 12 cases
   lost solely to **pseudonymization holds** (29 positive RUNS
   blocked: ED01/ED02/ED03, ET01 (3 variants), ED01_BOUNDARY,
   PE01_POS/BOUNDARY, SE04_POS/__DIRECT, HC01_POS-20) + 5 TP→FN
   transitions (PE01_POS, PE01_BOUNDARY_POS, SE04_POS__DIRECT,
   ED01_POS/BOUNDARY_POS, PE02/ED02/ED03_BOUNDARY_POS — partially
   offset by 4 FN→TP recoveries in the same window). The TP→FN
   transitions sit inside the ordinary-variability band (5.5% of
   cases flip between A reps); the **holds are the material driver**
   of the effective-recall gap (0.720 → 0.568).
2. **Hold-rate decomposition (65 runs = 21.9%)**: 40 `review_required`
   (coverage gaps / ambiguous mentions) + 13 unresolved self-ID
   link refusals + **12 `invalid_input` — a runner artifact**: gold
   variants with >40 messages exceed the single-batch cap (the same
   variants error in arm A as `invalid_input` — the gold's
   offline-only private 20-previous sweep also exceeds the
   production window). Excluding the structural 12, the
   pseudonymization hold rate is **17.8%**, systematic in 12 cases
   (all 3 reps) and stochastic in 19.
3. **Why the paired hold rate overstates production**: the paired
   runner CANNOT carry a roster — the gold format contains no display
   names and inventing name→P associations is forbidden (review
   requirement #4). With an empty roster every mentioned person is
   external, nothing links to a sender, and coverage gaps hold the
   batch. The **production-faithful measurements** — the live WAHA
   replay (rostered, real batch shapes): **0/46 holds**; the
   production identity gold (curated excerpts): 0.4% review rate —
   bound the production hold rate near zero. The paired result is a
   deliberately pessimistic upper bound for roster-less
   conversations (a senderless batch is rare in production: every
   message's sender carries a push name).
4. **New false positives**: 2 (`group/HA05_BOUNDARY_NEG__INDIRECT/NONE`)
   — group boundary cases, within the A-arm's own FP band (3 FPs).
5. **New false negatives**: 3 (`PE02/ED02/ED03_BOUNDARY_POS`) —
   boundary positives, inside the stochastic band.
6. **Arm A's own 25 unresolved** (15 `requires_review` — the
   analyzer's valid-but-unresolved path, production-persisted for
   human review; 9 `invalid_input` — the beyond-window gold variants;
   1 unresolved) — pre-existing analyzer behavior, not a
   pseudonymization effect.

**Focused identity-reference cases** (proposed labels, pending
approval): `P1`, `P1/P3`, `P1/P3/P7` and `monitored_child/P3` are
interpreted as identity references / alternative identities —
FOCUS02–FOCUS07 pass 3/3 (correct decisions and evidence: the child
definitely not targeted, possibly involved, multiple third parties,
later-resolved uncertainty, historical multi-batch tokens, plain P
reference). FOCUS08 (multi-batch ambiguous concern + the child's own
distress) → TP 3/3 (evidence 2/3). FOCUS06/FOCUS04 confirm a
slash-token never implies confirmed child involvement. **FOCUS01**
(child definitely targeted) fails systematically at the analyzer's
harm-identification stage (F6) — a case-quality finding, reported
not tuned.

## 2D.4 — Performance, cost and load

**Agent/endpoint contract inputs**: batch ≤ 200 messages / 8 MB;
agent poll ~2 s; bounded redelivery on non-2xx; the model timeout
(90 s) is the batch-latency bound (see 2D.2 for the timeout ladder
and the agent-side UNKNOWN).

**Measured (live model)** — pilot (3 children, 9 batches, 45
messages, ingestion concurrency 8, model concurrency 4): batch
latency p50 3.91 s / p95 6.08 s; 7.16 msg/s; 9 model calls
(1.0/batch, 0.2/message at this workload's 5-messages-per-chunk
shape); zero holds. Token shape per call (calibrated from the
production-gold live runs): ~1,614 input / ~145 output.

**Measured cost** (gpt-6-luna illustrative list prices — pricing.yaml;
cost = measured model calls incl. retries and repairs × per-call
tokens; per-1,000-messages = total cost / processed messages × 1000):
$0.000234 per call. **Messages per model call is batch-shape
dependent** (validated, not assumed): the pilot workload chunks 5
messages/call → **$0.047/1k messages**; the live WAHA replay's real
distribution (46 messages / ~40 calls ≈ 1.2/call) → **≈$0.20/1k**;
the production-gold per-case shape (~2.6/call) → ≈$0.09/1k. At a
representative 30 messages/day/child: **$0.0014–0.006/day, ≈
$0.04–0.18/month per child** (input-dominated; one call per
(child,chat) chunk per batch — larger batches amortize).

**Simulated scenarios** (calibrated synthetic provider — 1.52 s mean
latency, measured token shape; every result labeled `simulated`):

| Scenario | Result |
|---|---|
| pilot (synthetic) | p50 3.07 s / p95 3.17 s; 9.6 msg/s; 1 call/batch |
| scale-50 (full run) | 750 msgs / 58 s; 12.9 msg/s; p50 3.02 s / p99 4.71 s; 0 holds |
| scale-500 (full run) | 7,500 msgs / 573 s; 13.1 msg/s; p50 3.02 s / p99 6.06 s; 0 holds; 10,000 registry rows |
| scale-7000 (FULL simulated run — all 7,000 children, 21,000 batches, 105,000 messages, 2.2 h) | 13.1 msg/s; p50 3.01 s / p95 4.56 s / p99 6.06 s; 0 holds; 140,000 registry rows; $4.91 total |
| slow-model (30 s latency) | p50 30.1 s; ALL persisted; zero holds (90 s timeout holds) |
| rate-limit (30% failures) | 12/18 held with bounded records; no loss; recovery verified |
| outage (10 s total) → recovery | all held with records; backlog fully drained on redelivery; zero loss |
| db-slow (+300 ms/commit) | p50 1.4 s; zero holds/losses |
| same-chat concurrency | 8/8 persisted; zero stale retries/conflicts |

**Cost extrapolation at 7,000 children** (from the FULL simulated
run's measured ratios — the per-child figures are extrapolations, the
ratios are measured): at 30 messages/day/child and this workload's
5-messages-per-call shape → **$0.0014/day, ≈$0.042/month per child →
≈$295/month at 7,000 children** for the pseudonymization stage
(range $0.04–0.18/child/month across the measured batch shapes — the
live WAHA replay's real distribution, ~1.2 messages/call, is the
conservative end). The cognitive analysis cost is unchanged by
pseudonymization (same envelope, similar token counts).

**Recommended production configuration** (unchanged by the review):
`GUARD_PSEUDONYMIZATION_TIMEOUT_SECONDS=90`;
`GUARD_PSEUDONYMIZATION_MAX_CONCURRENCY=4` (peak 4 observed; the
throughput bottleneck — ~2.6 calls/s/instance at the measured
latency, ~13 msg/s/instance; scale horizontally per instance cap);
`WAHA_STABLE_PSEUDONYMIZATION_MAX_ATTEMPTS=5`, `BACKOFF_SECONDS=60`;
ingestion (per-instance) batch concurrency ≈ 8. No architectural
changes — the measured bottleneck is the provider call itself.

## Legacy regression

- Full suite in legacy mode: **4,986 passed, 0 failed** (33
  deselected eval markers) — includes the new migration-safety and
  HTTP suites.
- Stable-mode suites (set the flag themselves): pass (33 + 9 + 5
  HTTP tests).
- `ruff check src tests` clean; changed files ruff-format clean;
  `mypy` (strict) clean.
- Legacy-mode invariants pinned by tests: zero pseudonymization model
  calls, zero identity allocations, frozen legacy cognitive prompt
  hash, media enrichment operational, notification/feedback paths
  and ACK/retry contracts unchanged.

## 2D.7 — The newsletter exemption (owner review addition)

`@newsletter` posts are published channel content and never enter the
pseudonymization pipeline (implemented in this PR; production remains
legacy mode):

* **Ingestion routing**: the batch boundary splits by the authoritative
  WhatsApp chat type — private/group → stable pseudonymization;
  `@newsletter` → the EXISTING legacy ingestion path. Mixed batches
  are handled independently; newsletter posts commit FIRST (a
  pseudonymization failure in a conversation chat never prevents
  channel ingestion and ACK — the partial-ACK contract, tested over
  real HTTP).
* **Invariants**: original channel id (no HMAC transformation), text,
  captions, URLs and media references; message ids, timestamps,
  deduplication and revision semantics; the existing newsletter
  analyzer behavior. Zero model calls, zero participant-identity and
  name-registry allocations, no sender-identity prerequisite.
* **Media enrichment**: newsletter-derived content (audio transcripts,
  image/video descriptions, document summaries, link inspections) is
  exempt from `DerivedTextPseudonymizer` — stored verbatim.
* **Downstream**: newsletter chats are exempt from the stable-mode P
  identifier contract (legacy label derivation for `@newsletter`
  chats in analysis and feedback-review reconstruction); the
  chat-metadata sync keeps running in stable mode (channel names apply
  like legacy; group names can never match pseudonymized group ids, so
  no third-party group display name is stored — the original privacy
  rationale holds for groups). Original channel identities also
  preserve future cross-child newsletter analysis caching.
* **Tests**: newsletter-only batches (zero calls/allocations,
  original everything, duplicates and revisions); mixed
  private/group/newsletter batches; posts without sender identity;
  provider outage with successful newsletter ingestion (service and
  real-HTTP levels); the derived-text exemption; legacy-mode behavior
  unchanged (full suite green).

## Remaining risks / unresolved cases

1. **The pseudonymization hold rate is the gating Phase 2E risk**
   (2D.3): production-faithful shapes show ~0% (live replay) to 0.4%
   (curated gold); the roster-less paired shape shows up to 17.8%.
   Monitor `waha_ingestion_failures` + the `waha.batch.stable.held`
   telemetry from the first production hour; the review-required
   operator procedure (delete/reset the record) must be staffed
   before cutover.
2. F4/F5 stochastic variance on the hardest cases (safe failure
   modes).
3. F6: the FOCUS01 focused case needs owner refinement (analyzer-side
   unresolved).
4. The focused fixtures' labels remain proposed (EDD rule).
5. Same-named external people across batches share a durable label;
   E-to-P promotion keeps historical labels; LID↔phone namespaces
   stay distinct (pre-existing documented limitations, unchanged).
6. The WAHA agent's HTTP timeout is unverified from this repository
   (2D.2) — a Phase 2E precondition.
7. Batch-endpoint latency now includes the model call (p50 ≈ 1.5–4 s
   per chunk; 30 s slow-model passes) — re-measure production
   latency budgets at cutover.

## GO / NO-GO for Phase 2E

**CONDITIONAL GO.** The deterministic contracts (privacy boundary,
ACK correctness — including true partial ACK over real HTTP —,
identity consistency, transactionality, failure handling) hold under
test and live replay; identity quality is 98.6–100% strict with no
semantic regressions; the cognitive decision-level impact of
pseudonymization is within ordinary model variability (agreement
0.939 vs 0.945) with identical evidence accuracy. The effective-recall
gap in the paired eval is operational (hold rate), not semantic, and
the production-faithful measurements bound it near zero — but it is
exactly the quantity to watch at cutover.

Phase 2E requires the owner's explicit approval of: (a) the findings
above (F3 approved; F4/F5/F6 accepted); (b) the focused-fixture
proposed labels; (c) the recommended production configuration; (d)
the agent-timeout verification in the UpCloud lab repo (≥ 120 s
recommended); and (e) a staffed review-required procedure with the
hold-rate telemetry watched from the first production hour. Nothing
in this phase activates stable mode or deploys anything.
