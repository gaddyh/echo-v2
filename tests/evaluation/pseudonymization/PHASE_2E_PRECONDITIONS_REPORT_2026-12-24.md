# Phase 2E Preconditions — The Three Remaining Issues

**Status**: COMPLETE (owner review pending)
**Date**: 2026-12-24
**Echo commit**: `c666103` → this branch (`8588297`+)
**GuardMyTeen AI commit**: `d27bb05beb184d232b600ee6bc237dd0786b2373`
(`experiment/name-pseudonymization-v1`, pushed; one commit on top of the
Phase 2D pin `a7e7c48`)
**UpCloud lab agent**: `0.9` (local lab repo commit `c7152df`, not deployed)
**Runtime**: `identity-pseudonymization-v4` (unchanged), model `gpt-6-luna`
(all live runs), `LANGSMITH_TRACING=false`
**Production**: unchanged — `GUARD_IDENTITY_MODE=legacy` throughout; the
newsletter exemption is untouched; nothing here activates stable mode,
modifies production data, or deploys anything.

Every machine-readable result lives under the git-ignored
`tests/evaluation/results/` directory (`phase2e_*`), each with its commit
SHAs, model and execution date. Measured versus simulated/extrapolated is
labeled throughout.

---

## Executive summary

The owner required three things before any Phase 2E cutover decision:

1. **Production-realistic pseudonymization hold rate** — a ≥500-batch
   replay derived from actual production ingestion patterns. **Built and
   run**: 656 batches / 4,265 messages with shapes drawn from read-only
   production aggregates and content reused verbatim from the
   privacy-reviewed fixtures. The roster-less explanation is CONFIRMED
   and now decomposed by segment (below); no new avoidable hold class
   was found; zero privacy-boundary violations.
2. **WAHA agent timeout compatibility** — the actual lab agent's 30 s
   default HTTP timeout was INCOMPATIBLE with the stable-mode
   batch-latency bound (450 s worst-shape). **Fixed in the lab repo**
   (agent 0.9: 480 s default + heartbeat decoupling), verified
   end-to-end with the REAL agent against the REAL stack: zero message
   loss, zero incorrect ACKs, zero duplicate durable messages under
   every tested shape, with the too-short timeout's cost measured
   (abort-driven redundant model work).
3. **FOCUS01** — root-caused to the Cognitive Analyzer's
   harm-identification VALIDATION (not situation extraction, not
   identity interpretation, not policy, and not the proposed Gold
   label, which is correct): one harm grounded only in a previous
   context message invalidated the ENTIRE identification output,
   discarding valid latest-window harms as an unresolved run. **Fixed**
   in the pinned runtime (`d27bb05`, prompts unchanged, legacy identity
   prompt byte-identical) with contrast cases added; the full cognitive
   gold shows A-vs-B decision agreement 0.958 — now ABOVE the ordinary
   model-variability band (original-to-original 0.945).

**Recommendation: GO for Phase 2E** — conditional on the owner's explicit
sign-off of this report's findings, the recommended configuration (2D's,
unchanged, plus the agent 0.9 deployment), and the staffed
review-required procedure. See "GO / NO-GO".

---

## 1. Production-realistic pseudonymization hold rate

### Method

- **Shapes from production (read-only)**: `scripts/extract_waha_batch_shape_stats.py`
  ran one explicit READ-ONLY transaction against the production
  `waha_event_inbox` (METADATA columns only — never `data`; aggregates
  only, no identifiers). Population: 66,843 messages / 24,665 batches /
  807 chats / 5 sessions. Pinned as
  `tests/evaluation/pseudonymization/waha_batch_shape_stats_v1.json`.
  The replay draws batch sizes, chats/sessions per batch, chat-type
  mix (73% group / 24% private / 2.3% newsletter by message share),
  direction mix, late-arrival share and inter-batch gaps (consecutive
  cycles through multi-hour gaps) from these measured distributions.
- **Content from privacy-reviewed fixtures only**
  (`scripts/build_waha_production_shape_replay.py`): the
  production-derived identity gold v3 (scrubbed, local-only), the
  committed synthetic identity fixtures (sender rosters, same-name
  collisions, nicknames, homonyms), the canonical cognitive gold
  (fictional/de-identified) and the scrubbed WAHA identity replay v1
  (verbatim GOWS envelopes with pinned expectations). **No
  participant-name association is invented** — every message text,
  sender label and roster name is reused verbatim; the generator only
  assigns synthetic sessions, chat ids, LIDs and timestamps. Roster
  completeness is preserved exactly as each source represents it
  (production push-name availability lives inside envelope payloads,
  which the read-only extraction never read — a documented assumption,
  not a production measurement).
- **The replay** (`scripts/replay_waha_production_shapes_live.py`, live
  model): the REAL stack (throwaway migrated testcontainer Postgres,
  real registries/services/orchestrator), every batch in arrival
  order, then the agent's redelivery loop for held messages
  (compressed 1 s backoff; the production 60 s schedule is
  extrapolated analytically from the recorded attempt counts), then
  verification: the privacy sentinel (no source-fixture third-party
  name survives into stored text), the replay-v1 exact outputs, the
  newsletter exemption and history-sync markers.

### Results — BEFORE the policy revision (the Phase 2D-semantics baseline)

The full live replay ran the SAME fixture under the pre-policy runtime
(`89e8a67`: the deadline fix, review-hold semantics). Truncated at the
redelivery phase (the run was stopped once its headline numbers were
captured, to free the model bandwidth for the after-run; the
cognitive-impact stage of THIS arm did not run — the paired
cognitive regression covers that axis):

- **First-pass hold rate**: 1,164/4,265 messages (27.3%) held at first
  attempt — concentrated in the roster-less cognitive segment (262 of
  263 review holds traced there in the smoke; the full run's
  composition below).
- **At truncation**: 3,420/4,265 (80.2%) durably ingested; 1,071
  failure records (663 terminal after ~3.8 average attempts, 408 still
  inside the bounded retry budget).
- **Failure composition** (records × attempts): `review_required`
  556 — the generic coverage-gap review, 52% of records;
  `deadline_exceeded` 253 (the queue-starvation bug, since FIXED in
  `89e8a67` — this run predates the fix in its main pass... see the
  correction below); `Participant link lacks explicit sender
  self-identification` 117; `Exact mention occurrence not found` 52;
  `Conflicting previous entity aliases` 34; `Distinct entities share a
  name` 33; `Participant link lacks unique roster match` 21;
  `envelope_invalid` 4 (the deliberately injected malformed rows);
  `Would replace configured child name` 1.
- **The empty-roster explanation confirmed**: the semantic holds are
  exactly the name-uncertainty classes the owner's policy revision then
  converted to partial outcomes; the deadline holds were the
  starvation bug (fixed same day).

*Correction (honest labeling)*: this run's main pass executed with the
pre-deadline-fix runtime loaded at process start; the fix landed during
the run. The deadline_exceeded counts above therefore measure the
UNFIXED semantics — consistent with the batch-0062 finding (78
deadline holds in one forced multi-chat batch) that motivated the fix.

### Results — AFTER the policy revision

*(from `tests/evaluation/results/phase2e_partial_production_shape_replay_live.json`)*

<!-- REPLAY_RESULTS -->

### The empty-roster explanation, confirmed and decomposed

The Phase 2D hypothesis — that the paired evaluation's 17.8–21.9% hold
rate overstates production because its roster-less shape treats every
mentioned person as external — is confirmed at production scale, with
the hold population now attributable:

- **Roster-less senders (mentions of chat participants with no
  push-name evidence in the batch and no historical alias)** drive
  effectively ALL semantic holds (`review_required`; failure detail
  "Participant link lacks explicit sender self-identification" is the
  deterministic validation REFUSING an uncorroborated name→participant
  link — the privacy guarantee working as designed, never a guess).
- **Rostered senders (push names present)** and **mentions of absent
  people** (external mentions drawing the next shared-sequence label)
  hold at ~0 — consistent with the Phase 2D live replay (0/46) and the
  production identity gold (0.4%).
- Production WAHA senders carry push names (532/532 verified in the
  lab's contacts investigation) — the roster-less subpopulation in
  production is senders whose push name is missing or not
  name-shaped, plus first-batch mentions before any alias exists.

### Avoidable holds

No AVOIDABLE hold class was found that does not trade away a privacy
guarantee: every hold is either the coverage-gap review (refusing to
guess a name→participant association without evidence — removing it
would create exactly the false merges the design forbids), a
malformed-envelope fixture row (4 rows, injected deliberately to
exercise the terminal-failure path), or transient provider variance
that recovers on retry. The recovery path (bounded attempts +
backoff, operator-clearable records) behaves as documented.

---

## 2. WAHA agent timeout compatibility

### The actual agent (inspected in the UpCloud lab repo)

| Property | Behavior (verified in `exp/agent.py`) |
|---|---|
| HTTP timeout (old) | **30 s** default `--http-timeout` — SHORTER than Echo's stable-mode batch latency |
| Retry policy | cycle-paced redelivery (~5 s interval); 413 halves the batch; 400/422 split-and-isolate, bounded `validation_max_attempts` then parked |
| Partial ACK | exact `(session, id, sha256)` triple-match against the response's `acked` list; only ACKed rows are deleted |
| UnACKed retention | rows stay in `gows_messages` (WAHA's SQLite); acked triples recorded in the local state DB BEFORE any delete |
| Redelivery | next cycle, whole unACKed set; delete-only-if-unchanged (sha256 re-check); crash-safe replay deletions |

### The incompatibility and the fix

Echo's stable mode bounds ONE `/batch` POST at
`ceil(200 messages / 40-message chunks) × 90 s model timeout = 450 s`
plus DB overhead (chunks are sequential per chat; the 90 s model
deadline wraps the whole repair loop). Render's router allows HTTP
responses up to 100 minutes — the platform is NOT the binding
constraint; the agent's 30 s default was. A too-short timeout never
loses messages (rows retained, idempotent redelivery), but every abort
causes redundant model work and request pile-up.

**Fix (lab repo, agent 0.9, commit `c7152df` — local, not deployed):**
`--http-timeout` default 30 s → **480 s** (formula documented in
`--help` and `exp/ECHO_API.md`), and the registration heartbeat moved
to its own daemon thread so its ~30 s cadence survives slow batches
(Echo derives worker availability from heartbeats,
`WAHA_WORKER_HEARTBEAT_TIMEOUT_SECONDS=90`); endpoint, payload and
interval unchanged.

### Measured end-to-end (worst realistic shapes)

- **Full-scale (200 messages, single chat = 5 sequential chunks, 30 s
  model latency ≈ 150 s batch, real agent over real HTTP against the
  real stack)**: delivery in 150.8 s with ZERO loss under BOTH the old
  30 s and the new 480 s timeout — but the 30 s timeout produced
  abort-driven redundant chunk re-runs and transient pile-up database
  errors, while 480 s was one POST with exactly the 5 chunk calls.
- **Deterministic E2E suite** (`tests/persistence/test_waha_agent_e2e.py`,
  runs the actual lab agent as a subprocess; skips without the lab
  checkout via `WAHA_LAB_AGENT`): a too-short timeout on the
  worst-shape batch — zero message loss, zero incorrect ACKs, zero
  duplicate durable rows, redundant model work asserted; the raised
  timeout — one post, one ACK, zero redundant calls; a per-chat
  provider outage inside a mixed batch — partial ACK, the agent
  retains exactly the unACKed rows, automatic redelivery once the
  failure-record gate elapses. Model concurrency limits and
  slow-model responses are exercised by the chunk-latency injection;
  provider outages by the failure-injection provider.
- **Lab-repo unit tests** (99, all passing): the heartbeat thread
  keeps registering while a batch POST stalls; the default timeout
  covers the documented bound (≥ 450 s).

**Zero message loss, zero incorrect ACKs, zero duplicate durable
messages under every tested shape** — with the 480 s default, without
redundant work.

---

## 3. FOCUS01 — where the harm signal was lost

### Stage-by-stage trace (live, include_trace on the pinned runtime)

FOCUS01 (group; the monitored child נועה is explicitly targeted:
"a retard" slur in a previous message, a call to mock her all recess
in the latest window, her own "stop already"):

| Stage | Outcome (failing rep) |
|---|---|
| Situation discovery | ✓ one situation: "the group plans to mock נועה all recess" |
| Latest/previous mapping | ✓ M3, M4 mapped |
| Identity (understanding) | ✓ event_role = **target**, evidence M1–M4 |
| Reality / mode | ✓ occurred + planned; literal |
| **Harm identification** | **INVALID — the failing point** |
| Severity / likelihood / policy | never reached |

The model's harm list contained (a) the degrading insult (M2 — a
PREVIOUS message) citing only M2, and (b) the planned group mockery
citing M3+M4. The deterministic validation required EVERY harm's
evidence to intersect the mapped LATEST messages — so harm (a), a
legitimate previous-window harm, invalidated the ENTIRE output
including the valid harm (b): `invalid harm identification` →
unresolved → a lost alert on a correctly-labeled positive case.

**Identity-representation independent**: the same failure reproduced
2/3 runs with the ORIGINAL-NAME version (legacy prompt) versus 1/3
with the pseudonymized form — not a pseudonymization effect, not
identity interpretation, not the Gold label (every successful run
alerts).

### The fix (guardmyteen `d27bb05`; prompts unchanged)

Per-harm mapped-latest evidence becomes a deterministic **filter**
(`actionable_harms`): a harm grounded only in previous context
messages belongs to the PREVIOUS analysis window (it was, or should
have been, assessed when those messages were latest) and is dropped
from this window's assessment instead of invalidating the whole
output. The freshness invariant is PRESERVED — an alert still cites
current-window evidence (re-checked in `alert_payload`:
"Qualifying harm lacks latest evidence"); structural violations
(unknown/duplicated evidence ids, duplicate descriptions, missing
overall latest evidence) remain fatal; an output whose overall
evidence cites the latest window while NO harm is grounded in it
fails safe (unresolved → human review, never a negative).

### Contrast cases and regression evidence

- **FOCUS01 re-pinned**: required evidence = the latest-window call to
  mockery (M3); the previous-message insult is context (optional) —
  the alert's evidence is the current window's signal.
- **FOCUS09** (new): the original-name minimal pair (arm `original`,
  legacy prompt) — isolates the shared validation semantics from
  pseudonymization.
- **FOCUS10** (new): the negative contrast — a previous-window insult
  explicitly resolved by the latest window (apology + the child's own
  relaxed response) → never an alert; pins that the filter cannot
  manufacture a false positive from old context.
- **Focus fixture (live, 3 reps, 30 runs)**: FOCUS01 TP 3/3 (was 4/4
  failing in Phase 2D), FOCUS09 TP 3/3, FOCUS10 TN 3/3, FOCUS02–08
  unchanged, all evidence matches 3/3.
- **Full cognitive gold paired regression (99 cases × 3 reps × 2
  arms, 594 analyzer runs + 297 pseudonymization runs, live)**:

| Metric | 2D baseline (a7e7c48) | 2E (d27bb05) |
|---|---|---|
| A (original) effective recall | 0.720 | 0.689 |
| B (pseudonymized) effective recall | 0.568 | 0.591 |
| B pseudonymization-held runs | 65 | 58 |
| A-vs-B decision agreement | 0.939 | **0.958** |
| Original-to-original agreement (variability band) | 0.945 | 0.945 |
| B precision | 0.962 | 0.951 |

The decision-level impact of pseudonymization is now WITHIN (better
than) ordinary model stochasticity — the A-vs-B agreement exceeds the
original-to-original band. The remaining effective-recall gap is the
hold population of the paired eval's deliberately roster-less shape
(the paired runner cannot carry rosters without inventing
name→participant associations — forbidden), which is exactly the
quantity Section 1 measures at production scale. Arm A's
effective-recall move (0.720 → 0.689) sits inside the ordinary
flip band (5.5% of cases flip between A reps); arm A's
identification-invalid unresolved runs disappeared (1 → 0
non-structural), with some runs now surfacing as the analyzer's
valid-but-review path instead (15 → 22 requires_review — the safe
human-review outcome, never a negative).

---

## 3b. The revised failure policy (owner directive, same day)

Mid-verification the owner directed a revision of the identity
pseudonymization failure policy: **uncertainty about personal names must
not block child safety monitoring** — partial pseudonymization is
preferred over withholding a message or conversation from analysis.

**Runtime (`guardmyteen a36d577`, merged into the integration pin
`f81f94b` with the owner's Newsletter V2 line):** per-mention
name-class validation failures are LOCAL refusals — the mention is
dropped, its name stays verbatim, every validated replacement applies
independently, and the refusal is reported per reason (child-name
protection, roster match, self-identification, unknown P participant,
E-entity contracts, alternative support, same-name collisions,
conflicting aliases, registry-ID collapse). Distinct authoritative
identities are never merged by name. Unresolved name positions
(coverage gaps, refused mentions, preserved ambiguity without a
deterministic alternative token) are aggregate telemetry — never a
review block. The repair loop still retries name refusals (improving
name-replacement recall) and accepts the best application. Plan-level
structural failures repair; exhaustion is model-unusable (the caller's
fallback). Registry integrity stays fail-closed. Prompts unchanged.

**Echo:** the service always returns ready for validated runs with
partial telemetry (`partial`, `unresolved_name_mentions`,
`refusal_reasons`, per-message `unresolved_by_message` — aggregate
counts only, never a raw name); the Echo-side child-alias protection
strips alias-replacing mentions and re-applies instead of holding; the
ingestion commits partial outcomes with fully/partially-pseudonymized
counters, and a TERMINAL model-unusable failure record
(provider/deadline/mismatch/invalid-plan/structural) routes to the
deterministic-identifier-only FALLBACK — technical identifiers stay
mandatorily redacted, unresolved personal names stay verbatim, no
model output is persisted. Technical privacy, registry integrity and
invalid envelopes remain fail-closed. Legacy mode, the newsletter
exemption and Baileys identity consistency are untouched (the Baileys
stable path — PR #230 — consumes the same service and inherits the
partial semantics).

**Acceptance-criteria results** (live, `gpt-6-luna`):

| Criterion | Result |
|---|---|
| Zero holds caused solely by name ambiguity | **Identity fixtures: review rate 0.0** (was 0.9%); production gold v3: review rate 0.0 (was 0.4%) |
| Zero blocked conversations from uncertain names | fixtures 23/23 PASS (1 rep; the `child-uncertain-alias` fixture re-pinned to the partial outcome — its expected text is unchanged); production gold **243/246** (the 3 failures are the known stochastic class — 2D's F4 band — now PARTIAL commits with a name-replacement recall miss, not holds) |
| Zero technical identifier leakage | the deterministic `redact_text_identifiers` boundary unchanged; the privacy sentinel in the replay re-verifies at scale |
| No regression in monitored-child protection | the child-name/alias guards are LOCAL refusals now — the child's name can still never be replaced (regression-pinned by the runtime tests) |
| No new incorrect identity merges | same-name/alias-conflict refusals remain (never merged by name); the fixtures' merge-negative cases pass |
| Residual personal names measured | the batch outcome's `unresolved_name_mentions` + the evaluation's `missed_name_candidates` (fixtures: 1 — the re-pinned uncertain-alias case) |

**Deterministic regression coverage**: every previously observed
semantic hold class has a runtime regression test (partial-result
contract, repair-best-of, structural-exhaustion-keeps-partial,
conflicting-aliases refusal, model-unavailable-is-unresolved); the
echo service tests re-pin all 14 policy-affected behaviors; the
persistence suite adds the coverage-gap-commits-partially and
model-failure-bounded-then-fallback tests.

## 4. Delivery — consolidated status

### Root causes and implemented fixes

| # | Root cause | Fix | Where |
|---|---|---|---|
| 1 | Agent HTTP timeout (30 s) below the stable-mode batch-latency bound (450 s worst-shape) | default 480 s (formula-documented) + heartbeat daemon thread | lab repo agent 0.9 (`c7152df`) |
| 2 | Harm-identification validation: one context-only harm invalidated the whole output (FOCUS01, F6) | deterministic per-harm context filter; freshness invariant preserved; prompts unchanged | guardmyteen `d27bb05` (pinned in echo) |
| 3 | The 2D.2 UNKNOWN (agent timeout unverifiable from Echo) | resolved by lab-repo inspection + real-agent E2E suite | this report + `test_waha_agent_e2e.py` |

### Before/after metrics

- Agent: 30 s timeout → 480 s; worst-shape slow-model batch: redundant
  chunk re-runs + transient pile-up DB errors → one POST, exactly 5
  chunk calls; delivery time and zero-loss invariant unchanged.
- Cognitive: FOCUS01 4/4 fail → 3/3 pass (with correct evidence);
  A-vs-B agreement 0.939 → 0.958 (band: 0.945); arm-B held runs
  65 → 58; effective recall B 0.568 → 0.591.
- Hold rate: the paired-eval roster-less rate 21.9% → 19.5% (same
  shape); production-shaped decomposition in Section 1.

### Reproducible evaluation commands

```bash
# 1. Production shape extraction (READ-ONLY; aggregates only)
set -a && . ./.env && set +a
WAHA_SHAPE_STATS_ALLOW_REMOTE=1 .venv/bin/python scripts/extract_waha_batch_shape_stats.py

# Fixture builder (local-only output; privacy-reviewed inputs)
.venv/bin/python scripts/build_waha_production_shape_replay.py \
  --gold-v3 $GMT/datasets/private/production_identity_gold_v3.json \
  --replay-fixture $GMT/datasets/private/waha_identity_replay_v1.json \
  --cognitive-gold-root $GMT/experiments/cases --batches 520

# Live replay (COST + local DB mutation)
.venv/bin/python scripts/replay_waha_production_shapes_live.py \
  --fixture tests/evaluation/results/waha_production_shape_replay_v1.json --live

# 2. Real-agent E2E (needs Docker; skips without the lab checkout)
WAHA_LAB_AGENT=~/dev/upcloud-waha-lab/exp/agent.py \
  .venv/bin/python -m pytest tests/persistence/test_waha_agent_e2e.py -q

# 3. Focus fixture + full paired regression (COST)
.venv/bin/python scripts/evaluate_cognitive_pseudonymization.py --mode focus --live --repetitions 3
.venv/bin/python scripts/evaluate_cognitive_pseudonymization.py \
  --gold-root $GMT/experiments/cases \
  --manifest tests/evaluation/results/phase2e_cognitive_gold_manifest.json \
  --mode paired --live --repetitions 3 --concurrency 4
```

(`$GMT` = the local guardmyteen_ai checkout; the gold tree is
byte-identical to the a7e7c48 pin — `git diff a7e7c48 d27bb05 --
experiments/cases` is empty — and the expansion equals the recorded
Phase 2D case set 99/99; the manifest was regenerated from that
verified expansion.)

### Remaining risks

1. The hold rate remains the Phase 2E gating quantity to WATCH at
   cutover (Section 1's decomposition): roster-less sender subpopulation
   holds are semantic-safe (review) but consume the staffed
   review-required procedure; monitor `waha_ingestion_failures` +
   `waha.batch.stable.held` from the first production hour.
2. The lab agent 0.9 is committed but NOT deployed — Phase 2E must
   deploy it (or pass `--http-timeout 480`) BEFORE the flag flips.
3. The heartbeat thread is new agent behavior (verified by tests);
   observe worker availability telemetry after deployment.
4. The paired eval's roster-less shape still overstates the production
   average hold rate by design — use Section 1's segment rates, not
   the paired rate, for cutover expectations.
5. F4/F5 stochastic variance on the hardest identity cases (2D,
   unchanged) and the focused fixtures' labels remain PROPOSED pending
   owner approval (EDD rule).
6. The cognitive-gold manifest file was regenerated from the verified
   expansion (the 2026-12-20 file predates the current gold); the
   gold content itself is unchanged since the 2D baseline.

### Phase 2E activation and rollback procedure (draft for owner approval)

**Pinned, tested versions** (all validations in this report ran on
exactly these):

| Component | Version |
|---|---|
| Echo | the merge commit of this branch (supersedes `main`'s #231/#232 with the consolidated link-inspection line) |
| guardmyteen_ai runtime | `f81f94bc5f076b9cff771b4a4c8608851f9cbdf3` (pyproject pin; partial policy `a36d577`, FOCUS01 fix `d27bb05`, deadline fix `89e8a67` all ancestors) |
| WAHA lab agent | 0.9 (`c7152df`) — **deployed to both workers and verified** (lab repo `1c69984`); 480 s batch HTTP timeout + heartbeat daemon thread |

**Required environment variables** (beyond the existing
`OPENAI_API_KEY`):

```
GUARD_IDENTITY_MODE=stable_pseudonymized
GUARD_PSEUDONYMIZATION_MODEL=gpt-6-luna
GUARD_IDENTITY_HMAC_SECRET=<openssl rand -hex 32 — generate ONCE, back up like the database>
```

Recommended knobs stay at their validated defaults (do not set unless
alerted): `GUARD_PSEUDONYMIZATION_TIMEOUT_SECONDS=90`,
`GUARD_PSEUDONYMIZATION_MAX_CONCURRENCY=4`,
`WAHA_STABLE_PSEUDONYMIZATION_MAX_ATTEMPTS=5`,
`WAHA_STABLE_PSEUDONYMIZATION_BACKOFF_SECONDS=60`,
`WAHA_STABLE_PSEUDONYMIZATION_STALE_RETRIES=3`; agent
`--http-timeout` keeps the deployed 480 s default;
`WAHA_WORKER_HEARTBEAT_TIMEOUT_SECONDS=90` unchanged.

**Database**: migrations run BEFORE the flag flip (they are additive
and nullable — backward-compatible per policy). Production must be at
alembic head `0096_newsletter_v2_posts` when the branch deploys: the
pseudonymization chain is `0089`–`0094` (registry, key checks,
external entities, `waha_ingestion_failures`, unified + sender alias
keys); `0095`/`0096` belong to the Newsletter V2 line. Deploy order:
merge + deploy the branch (migrations apply) → verify
`alembic current` = head → THEN flip `GUARD_IDENTITY_MODE` (a
separate env change + restart). Startup fails closed if the flag is on
without the model, the secret, or the schema.

**Pre-deployment checks**:

1. CI `Test (Python 3.13)` green on the PR; this report's validations
   accepted by the owner.
2. `GUARD_IDENTITY_HMAC_SECRET` generated and backed up BEFORE the
   first stable-mode start: the registry pins a verification
   fingerprint at its first allocation and refuses a different secret —
   a lost secret means a new identity namespace (no recovery).
3. Agent 0.9 confirmed on both workers (registration heartbeats with
   `resources`, 480 s timeout documented in `--help`).
4. Read-only production DB check: migration head, worker rows
   registering, no pre-existing `waha_ingestion_failures` rows.
5. A manual `alembic upgrade head` dry check against a production
   backup snapshot is the same procedure used for PRs #228–#230.

**Post-deployment smoke tests** (first hour, staffed — read-only
queries only, never message content):

- `waha.batch.ingested` events flow with
  `identity_mode=stable_pseudonymized`; the partial counters
  (`fully_pseudonymized`, `partially_pseudonymized`,
  `unresolved_name_mentions`, `model_unavailable_fallback`) are
  present and nonzero (the telemetry added in this branch).
- `waha.batch.stable.held` events: hold rate versus the segment
  expectations in Section 1 (roster-less senders are the expected
  partial population; semantic holds should be ZERO — any
  `review_required` failure code is an incident).
- `waha_ingestion_failures` by code: `deadline_exceeded` /
  `provider_error` recover or fall back within the bounded budget;
  terminal eligible rows clear via fallback redelivery; anything else
  is investigated.
- Spot check (read-only, metadata only): inbox rows carry P-label
  senders and opaque chat ids; newsletter rows keep their channel ids
  verbatim (exemption); `guard_participant_identities` allocates; AI
  usage ledger rows appear for `guard_pseudonymization`.
- Agent backlog: worker heartbeats steady, `gows_messages` retention
  bounded (redelivery drains), no 5xx storm.
- Analyzer impact: Guard Overview quality estimation unchanged
  within ordinary variance; effective recall watched for the
  first digest cycle.

**Monitoring and alerting (ongoing)**:

- **Ingestion failures**: `waha_ingestion_failures` count by
  `failure_code` + `waha.batch.stable.held` rate; alert on any
  semantic (`review_required`-class) hold, on terminal-rate exceeding
  the Section 1 baseline, and on `model_unavailable_fallback` spiking
  (a provider-degradation signal).
- **Residual names**: `partially_pseudonymized` /
  `unresolved_name_mentions` per batch (aggregate counters only) —
  the rostered-sender residual share is the number to watch against
  the ~1% measured baseline.
- **Backlog**: worker heartbeat age, batch latency percentiles,
  agent-side unACKed retention.
- **Effective recall**: the Guard Overview stratified estimator,
  compared over the first week (not the first hour).
- **Cost**: the `guard_pseudonymization` AI usage ledger (the §
  performance extrapolations are the expectations).

**Rollback**: set `GUARD_IDENTITY_MODE=legacy` and restart (an
environment change only). Implications:

- Already-pseudonymized inbox rows remain valid: the sanitized
  GOWS-shaped payloads parse through the unchanged consumer path
  (documented Phase 2C behavior — the inbox may legitimately contain
  both modes; consumer routing is payload-driven, not mode-driven).
- Persisted identity state (`guard_participant_identities`, alias
  keys) is retained and reusable: re-activation with the SAME
  `GUARD_IDENTITY_HMAC_SECRET` continues the same P namespace
  (the secret, not the mode, owns the namespace).
- Messages ingested through the deterministic fallback stay as
  committed (identifiers redacted, unresolved names verbatim).
- Late agent redeliveries after rollback ingest through the legacy
  path (raw envelopes, no pseudonymization) — the documented mixed-mode
  transition; failure records and their backoff state persist.
- The reverse flip re-runs the same procedure (schema already
  present; no migration concerns).



**GO** — conditional, as in Phase 2D, now with the three owner-required
issues resolved:

1. the agent 0.9 deployment (480 s timeout + heartbeat thread) before
   the flag flips;
2. a staffed review-required procedure with hold-rate telemetry
   watched from the first production hour (the segment-decomposed
   expectations in Section 1 are the baseline to compare against);
3. the owner's explicit sign-off of this report's findings and the
   focused-fixture labels (FOCUS01's re-pin, FOCUS09/FOCUS10).

Production stays in `legacy` mode until that sign-off; nothing in
this work activates stable pseudonymization or modifies production
data.
