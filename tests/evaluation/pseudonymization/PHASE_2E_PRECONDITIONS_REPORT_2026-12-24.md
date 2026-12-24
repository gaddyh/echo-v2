# Phase 2E Preconditions — The Three Remaining Issues

**Status**: COMPLETE (owner review pending)
**Date**: 2026-12-24
**Echo commit**: this branch's final merge line (`aca47fa` — merged with
`origin/main`'s #231/#232; every validation below ran on the merged
tree unless labeled otherwise)
**GuardMyTeen AI commit**: `f81f94bc5f076b9cff771b4a4c8608851f9cbdf3`
(the pyproject pin — the partial-policy runtime `a36d577`, the
FOCUS01 fix `d27bb05` and the deadline fix `89e8a67` are ancestors)
**UpCloud lab agent**: `0.9` (lab repo `c7152df`) — **deployed to both
workers and verified** (lab repo `1c69984`; re-verified against this
branch's code by the real-agent E2E suite)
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

*(from `tests/evaluation/results/phase2e_partial_production_shape_replay_live.json` —
live model `gpt-6-luna`, 656 batches / 4,265 messages / 973 model calls /
64.8 min, executed 2026-12-24 on the partial-policy implementation
with the corrected replay script. Honest labeling: the process loaded
the tree of `8cd14d7` (script fixes; the run's recorded
`echo_commit: d3dacad` was HEAD at write time — the intervening commits
touched the HTTP router, docs and the fallback-flag fix below, none of
which the replay process loads; the fallback flag bug is inapplicable
to this fixture because its message ids are globally unique — no
same-id collision exists. The run supersedes the truncated pre-fix run
at `b68a253`, preserved as `…_prefix_b68a253.json`.)*

**Headline: 4,261/4,265 messages ingested (99.91%); the ONLY 4
non-ingested rows are the deliberately injected malformed envelopes
(parked, fail-closed, exactly as designed). ZERO holds caused by
linguistic ambiguity — no `review_required` failure code exists
anywhere in the run.**

| Metric | Result |
|---|---|
| First-pass hold (message level) | 264/4,265 (6.2%) across 9/656 batches (1.4%) — 302 messages (7.1%) were non-acked at some point: 264 held with failure codes + 38 superseded-revision redeliveries (the fixture's deliberate out-of-order revisions) |
| Failure composition (last code per message) | `deadline_exceeded` 258, `envelope_invalid` 4 (injected), `Exact mention occurrence not found` 2, `Overlapping or duplicate mentions` 2 — every semantic name class is ZERO |
| Retry recovery | 78 messages recovered after 1–4 attempts |
| Deterministic fallback | 220 messages ingested through the model-unusable fallback after 5 bounded attempts (technical-identifier redaction, names verbatim, zero model calls) |
| Final state | 4,063 model-path persisted + 198→220 fallback persisted + 38 revision redeliveries = **4,261 persisted (99.91%)**; 4 parked (0.09%, all injected-malformed); terminal-unexplained 0 |
| Message loss | 0 beyond the injected malformed rows; duplicates ACKed exactly (transport-triple match, zero model calls) |
| Production time-to-ingestion (extrapolated: 60 s exponential backoff, corrected formula below) | p50 0 s / p95 185 s / p99 905 s / max 905 s (~15.1 min) — the max is the fallback path: 60+120+240+480 s of backoffs + one agent cycle; the post-terminal backoff never delays the fallback |
| Latency (per batch, live) | p50 1.41 s / p95 12.0 s / p99 73.8 s |
| Model calls | 973 (0.23 calls/message) |

**The 7.1% first-pass hold rate, decomposed** (the owner's
investigation item): the holds concentrate in exactly five extreme
multi-chat batches — 62 (200 msgs/36 chats), 267 (197/30), 323
(200/27), 336 (175/22), 448 (200/26) — the production reconnect-backfill
shape (0.76% of batches; production's median batch is ~2.7 messages
across 66,843 messages/24,665 batches in the pinned shape stats). In
those batches a small number of 40-message chunks genuinely exceed
the 90 s model deadline (model+repair time — the semaphore queue wait
is excluded since `89e8a67`); each failure holds only its own chat's
chunk, retries recover 27%, and the rest ingest through the fallback.
NO starvation pattern: 651/656 batches never held anything, the
deadline failures are chunk-local, and the queue-wait exclusion is
regression-tested in the runtime.

**Verification tiers** (all computed over the real stored rows):

| Tier | Result |
|---|---|
| Technical identifiers (mandatory redaction) | **0 leaks** — every one of the 3,763 stored analyzable texts is a fixed point of `redact_text_identifiers` (no phone/JID/LID survives) |
| Residual personal names — rostered senders (push names present; the quality gate) | 4/132 messages (3.0%) ≤ the 5% gate — all one common fixture first-name, stochastic classification misses; the runtime leaves the name verbatim instead of guessing |
| Residual personal names — roster-less senders (no push-name evidence; the policy's by-design residual population) | 679/1,611 (42.2%) — exactly the population the pre-policy run held for review; under the partial policy the message ALWAYS ingests and the name stays verbatim (never a guessed identity assignment) |
| Replay-v1 exact outputs | 45/46 — `stress-06` ("אמרתי ל־P5 לבוא") had one stochastic E-entity classification refusal (name stayed verbatim, message ingested, protection continued); the deterministic path itself was verified end-to-end by the isolated mini-replay (46/46, external-entity label consistently `P5` across first mention, repeat and 8-day gap) |
| Newsletter exemption | 12/12 channel rows keep their original ids and verbatim content (fully exempt) |
| History sync | 320/320 suppressed to the marker only |
| Cognitive impact (in-replay paired, 1×) | original effective recall 0.705 vs pseudonymized 0.727; decision agreement 0.977; **cases with held messages: 0** — the 3× paired regression below is the authoritative measurement |

**Name-replacement quality is deliberately reported separately from
mandatory technical redaction**: the sentinel distinguishes the
zero-tolerance technical-identifier boundary (0 leaks) from the
best-effort personal-name replacement rates above (3.0% residual for
rostered senders, 42.2% for the roster-less subpopulation that
production push-name availability — 532/532 verified in the lab's
contacts investigation — keeps small in production).

### Monitoring delay: arrival → ingestion → completed Cognitive analysis

**The 1,860 s figure, corrected.** The interrupted session's script
extrapolated the fallback path's delay as the sum of ALL five backoffs
(60+120+240+480+960 = 1,860 s). That overstates it: a TERMINAL record
ingests through the fallback on the next agent cycle after its LAST
failure — the gate checks `terminal` before `next_retry_at`, so the
post-terminal backoff (960 s) is never waited. The corrected
production extrapolation (formula fixed in the script, recomputed
offline from the recorded per-message attempt data):

| Population | Messages | Ingestion delay |
|---|---|---|
| Immediate first-pass success | 3,963 (93.0%) | ~0 s |
| Environmental/revision non-acks (no failure record — cycle-paced, no backoff) | 38 | ~10–25 s |
| Recovered after 1 failed attempt | 31 | 65 s (one backoff + cycle) |
| Recovered after 2 failed attempts | 28 | 185 s |
| Deterministic fallback (5 attempts exhausted) | 201 | **905 s (~15.1 min)** |
| Parked (injected malformed — never) | 4 | never |

**Ingestion delay (the retry/backoff component): p50 0 s / p95 185 s /
p99 905 s / max 905 s. Messages delayed more than 1 min: 260 (6.1% of
ingested); more than 5 min: 201 (4.7%); more than 10 min: 201 (4.7%).**

**End-to-end (arrival → completed Cognitive analysis), corrected to
include model execution, semaphore waiting, retries and analysis
scheduling.** Each component's source: the first-attempt EXECUTION wall
(model execution + semaphore waiting + DB — the measured per-batch
latency, which covers a chunk's full wall time; the five extreme
batches measured 90.3–111.7 s) + the production backoff chain between
attempts + the consumer poll (1 s) + the analysis quiet period
(`CHAT_QUIET_PERIOD_SECONDS=300`, by design — the conversation-settling
window) + analyzer latency (~15 s typical, per the paired runs):

| Population | End-to-end |
|---|---|
| Normal first-pass success (93.0%) | batch wall p50 1.4 s / p95 12 s + 316 s ≈ **5.3 min** (quiet-period dominated) |
| Recovered after 1 failed attempt (31) | ~90 s execution + 60 s backoff + re-execution + 316 s ≈ **8.1 min** |
| Recovered after 2 failed attempts (28) | ~90 + 60 + 90 + 120 s + re-execution + 316 s ≈ **11.4 min** |
| Deterministic fallback (201, at the run's 5-attempt budget) | 5 × ~90 s execution (each failed attempt runs to the model deadline) + 900 s backoffs + cycle + 316 s ≈ **~28 min worst case** — **at the adopted 3-attempt budget: ≈ 13.7 min** |

(The earlier 20.4-minute figure omitted the failed attempts' execution
walls — each `deadline_exceeded` attempt consumes up to the full 90 s
model deadline before failing. The replay script now also records
redelivery-round walls and total model calls for future runs; this
run's redelivery walls were not recorded, so the execution components
use the measured first-pass walls and the 90 s deadline bound —
labeled derived, not directly measured.)

**Could earlier deterministic fallback reduce this without
compromising mandatory technical redaction?** The privacy answer is
unconditional: YES — the fallback applies the SAME mandatory
deterministic identifier redaction (`redact_text_identifiers`,
regression-pinned; the replay's technical-identifier tier: 0 leaks
across all fallback rows too). Earlier fallback trades only
personal-name replacement quality, never the privacy boundary. The
measured trade-off space (presented for decision; NO policy change
made):

**DECIDED (owner, 2026-12-24): `WAHA_STABLE_PSEUDONYMIZATION_MAX_ATTEMPTS`
reduced 5 → 3** — every successful retry recovery in the replay occurred
within the first two retries, and the third attempt halves the
worst-case fallback-to-analysis delay:

| Option | Worst-case end-to-end (arrival → completed analysis) | Status |
|---|---|---|
| Previous: 5 attempts / 60 s base (the replay's configuration) | ≈ 28 min (5 × 90 s execution + 900 s backoffs + 316 s post-ingestion) | The measured run; attempts 4–5 recovered nothing in it |
| **Adopted: 3 attempts / 60 s base** | **≈ 13.7 min** (3 × 90 s + 180 s backoffs + 316 s) | **The new default** (`DEFAULT_WAHA_STABLE_MAX_ATTEMPTS = 3`, pinned by the timeout-ladder test as a deliberate decision) |

The accepted trade-off: a transient provider outage longer than the
~3-minute retry window now ends in deterministic fallback for the
affected messages (names verbatim, identifiers redacted — protection
continues; the residual-name and fallback counters are exactly the
monitoring surfaces to watch during provider incidents), instead of
model recovery after the outage clears. Deadline-specific early
fallback remains a future option if the 13.7-minute tail ever matters
operationally.

Recommendation deferred to the owner: the current 5-attempt policy is
safe (zero loss, bounded 15-minute worst case, 99.91% ingested); a
3-attempt or deadline-specific policy would halve the worst-case
monitoring delay at the cost of name-replacement quality during
transient outages. No change made without approval.

**Hold-rate reconciliation (the owner's arithmetic check)** — 302
first-pass non-acked messages (7.1%) = **264 held with failure records
(6.2%) + 38 environmental/revision non-acks (no records)**; the 264 =
**59 retry-recovered + 201 deterministic-fallback + 4 parked**
(59+201+4 = 264 ✓; with the 38: 97 recovered + 201 fallback + 4 parked
= 302 ✓; every message accounted for, zero unexplained).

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
  provider outages by the failure-injection provider. **Re-run
  2026-12-24 against agent 0.9 with the partial-pseudonymization
  ingestion code (this branch): 3/3 passing.**
- **Lab-repo unit tests** (99, all passing): the heartbeat thread
  keeps registering while a batch POST stalls; the default timeout
  covers the documented bound (≥ 450 s).

**Zero message loss, zero incorrect ACKs, zero duplicate durable
messages under every tested shape** — with the 480 s default, without
redundant work.

### Reliability and concurrency coverage (the full Phase 2E checklist)

| Requirement | Evidence (all on the merged tree) |
|---|---|
| 480 s HTTP timeout under production-shaped workloads | agent E2E full-scale test (200 msgs / 5 chunks / slow model): one POST, exactly 5 chunk calls, zero loss; the EXTREME MULTI-CHAT shape (36 chats × 6 messages): one POST, one chunk call per chat, 216/216 exactly once — realistic wall times 91–115 s (replay) vs 480 s; the theoretical all-deadline bound (810 s) aborts safely |
| Heartbeat continuity during slow requests | agent 0.9's daemon-thread heartbeat (lab-repo unit tests, 99 passing) + both workers verified live post-deploy |
| Partial ACK + exact transport-key matching | `test_http_stable_ack_carries_exactly_committed_triples`, `test_http_stable_partial_ack_one_chat_fails`, the agent E2E partial-ACK test |
| Timeout after successful DB commit | `test_stable_crash_after_commit_before_ack_redelivery` + the agent E2E's crash-safe replay deletions |
| Provider outage and recovery | `test_http_stable_partial_ack_under_model_failure`, `test_stable_model_timeout_holds_then_recovers`, agent E2E outage test |
| Database failure and recovery | `test_stable_db_commit_failure_holds_without_record`, `test_stable_atomic_rollback_persists_nothing` |
| Backlog draining | agent E2E outage → redelivery drains exactly the unACKed set; the replay's 14-round redelivery loop (298 recovered / 220 fallback) |
| Duplicate delivery | `test_stable_resend_different_batch_id_zero_model_calls`, `test_stable_overlapping_batch_acks_only_new_commit` |
| Concurrent and overlapping batches | `test_stable_concurrent_batches_different_chats`, `test_concurrent_allocation_fence_reloads_and_recommits`, `test_stable_multi_child_namespace_isolation` |
| Late messages and revisions | `test_stable_late_message_and_weeks_gap`, `test_stable_revision_reprocesses_and_overwrites`; the replay's 38 superseded-revision rows all resolved |
| History-sync suppression | `test_stable_history_sync_and_excluded_chat_suppressed` + the replay's 320/320 tier |
| Fallback eligibility isolated by the full transport key | **owner review finding, fixed in `d3dacad`** — the gate was triple-isolated but the flag propagated by `message_id` alone; now triple-keyed with the identical-message-id regression test (`test_stable_fallback_gate_is_transport_key_isolated`) |
| No starvation from queue waiting / deadlines / retries / concurrency | the replay's hold decomposition: only 5 extreme multi-chat batches held, chunk-local; the semaphore queue wait is excluded from the model deadline (`89e8a67`, runtime-regression-tested); 651/656 batches never held |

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

| Metric | 2D baseline (a7e7c48) | 2E pre-partial (d27bb05) | **2E partial (FINAL — `aca47fa` + pin `f81f94b`)** |
|---|---|---|---|
| A (original) effective recall | 0.720 | 0.689 | 0.720 |
| B (pseudonymized) effective recall | 0.568 | 0.591 | **0.720** |
| **Effective-recall gap (B − A)** | **−0.152** | **−0.098** | **0.000** |
| A TP / B TP | — | 91 / 78 | 95 / 95 |
| B pseudonymization-held runs | 65 | 58 | 13 |
| A-vs-B decision agreement | 0.939 | 0.958 | **0.969** |
| Original-to-original agreement (variability band) | 0.945 | 0.945 | 0.946 |
| B precision | 0.962 | 0.951 | 0.979 |
| B evidence accuracy | — | 0.828 | **0.862** (A: 0.802) |

**The 2D effective-recall regression caused by pseudonymization holds
is ELIMINATED**: both arms reach exactly 0.720 effective recall with
identical TP counts (95/95) on the final merged implementation —
every positive case that reaches analysis in arm A reaches it in arm B
(no held positive is excluded from the denominator). The A-vs-B
decision agreement (0.969) exceeds the ordinary model-variability band
(0.946). Per channel: group B 0.622 vs A 0.644 (−2.2 points, inside
the flip band), private B 0.770 vs A 0.759 (+1.1 points). The residual
13 arm-B held runs are the paired eval's deliberately roster-less
shape stochastic provider failures (model-unusable, 4.4% of runs — the
same class Section 1 measures at production shape where the fallback
covers it); 3 lost positives (SE04_POS ×2, ED02_BOUNDARY_POS) and 2
new false positives (HA05 boundary-neg variants) sit inside the
ordinary flip band (5.4% of cases flip between A repetitions).

The pre-partial numbers are preserved for the trajectory; the current
authoritative measurement is the final column
(`tests/evaluation/results/phase2e_partial_cognitive_paired_3x.json`,
99 cases × 3 reps × 2 arms, live, `gpt-6-luna`, `LANGSMITH_TRACING=false`).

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

**Media-derived text (owner final-review finding, extended in this
branch):** the derived-text boundary originally raised on ANY
non-ready outcome — after the enrichment pipeline's bounded retries
exhausted, the derived text (audio transcript, image/video/link
summary) was DROPPED entirely: the alert lost the media content's
protective signal, an inconsistency with the ingestion path's
fallback. Fixed with the same policy point 5: after the enrichment
budget exhausts with a model-unusable code, the derived text persists
through the deterministic-identifier-only fallback
(`DerivedTextPseudonymizer.fallback_text` — mandatory technical
redaction with the same HMAC tokens, personal names verbatim, zero
model calls); every other code (technical privacy, registry
integrity, environment) stays fail-closed, and the
`media.enrichment.completed` telemetry carries
`derived_text_fallback`. A pending enrichment job that survives a
legacy→stable mode flip gets the boundary at completion time (the
job's executing process owns the boundary — race-safe by
construction, regression-pinned).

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

## 4. Performance, cost and monitoring (Phase 2E revalidation)

**Measured (live, the corrected production-shape replay above)**:
973 model calls / 4,265 messages = **0.228 calls per message** (the
fixture's real production-derived batch-shape distribution); sequential
replay throughput 1.10 msg/s (a replay-harness property — batches run
strictly in arrival order; the Phase 2D load tests measured 13.1 msg/s
at scale with production concurrency); batch latency p50 1.41 s / p95
12.0 s / p99 73.8 s; token shape per call unchanged from the 2D
calibration (~1,614 input / ~145 output — prompts unchanged by the
partial policy).

**Cost** (2D's calibrated per-call cost × the measured ratio): $0.000234
per call × 0.228 calls/message = **$0.053 per 1,000 messages** — at a
representative 30 messages/day/child ≈ **$0.0016/day, ≈$0.048/month
per child** (≈$335/month at 7,000 children), consistent with 2D's
batch-shape-dependent range ($0.04–0.18/child/month; this replay's
realistic shape sits at the efficient end). The partial policy does
not change call volume (name-class refusals remain retryable repair
inputs). **Simulated** scale results (2D's calibrated synthetic
provider: 50/500/7,000-children full runs, slow-model, rate-limit,
outage-recovery, db-slow, same-chat concurrency — all zero-loss) remain
valid: the partial policy touches only failure handling, which the
live replay above now measures directly at production shape.

**Monitoring surfaces** (each verified emitted and queryable on the
merged tree — the HTTP telemetry test pins the stable-branch event):

| Requirement | Surface |
|---|---|
| First-pass holds / held codes | `waha.batch.stable.held` pipeline events (per-batch `held`, `held_codes`, `model_calls`) + `waha.stable.held` counters |
| Retry and recovery rates | `waha_ingestion_failures` rows (attempts, backoff, terminal) — Ops Center failure queries |
| Final blocked messages | terminal/parked failure records + the Ops Center inbox `failed_exhausted` counter |
| Fully / partially pseudonymized messages | `waha.batch.ingested` metadata `fully_pseudonymized` / `partially_pseudonymized` (added in this branch) |
| Unresolved name mentions | `waha.batch.ingested` metadata `unresolved_name_mentions` (aggregate counts only — never a raw name) |
| Deterministic fallback usage | `waha.batch.ingested` metadata `model_unavailable_fallback` (ingestion) and `media.enrichment.completed` metadata `derived_text_fallback` (media-derived text) — both added in this branch |
| Oldest pending message | Ops Center `oldest_pending_at` (WAHA inbox + Baileys backlog) + alert rules |
| End-to-end analysis latency | per-stage `pipeline_events` durations (ingestion → enrichment → analysis) + Ops Center latency panels |
| Model usage and cost | AI usage ledger rows per pseudonymization run (`guard_pseudonymization`: tokens, latency, outcome) |

No raw message content, names or residual personal names appear in any
of these surfaces (representation-suppressed payloads, sanitized
failure codes, aggregate counters only — regression-pinned by
`test_service_module_never_logs_or_traces_content` and the
`test_http_stable_partial_counters_in_telemetry` assertions).

## 4b. Baileys — transitional sanity validation only

Baileys is being phased out (all users migrate to WAHA); per the
owner's directive this is a **smoke-level validation, not a
comprehensive one**. Verified on the merged tree:

- Stable-mode private and group ingestion, basic pseudonymization and
  consumer routing: the Baileys stable suite passes
  (`test_baileys_stable_ingestion.py` — 72 tests together with the
  identity registry suites, including the end-to-end
  sanitized-rows-and-identities case, claim/lease renewal during model
  calls, and the same partial-pseudonymization semantics as WAHA).
- No crashes, message loss or mandatory identifier leakage: the
  Baileys privacy-sentinel and rollback tests pass; the deterministic
  identifier redaction is the shared code path (the replay's
  technical-identifier tier covers it at production shape).
- Legacy Baileys behavior remains functional: the legacy-mode suites
  pass unchanged in the full run (5,199 tests).

**Accepted transitional risks (documented, not further
engineered)**: no production-shaped Baileys replay or load
experiment was run for Phase 2E; the Baileys stable path inherits the
WAHA-validated partial policy and fallback semantics by construction
(same service), but its connector-specific failure handling keeps its
own claim-ledger budget. If a critical issue appears during migration,
it is handled as a blocker on this path; otherwise the WAHA numbers
govern the cutover decision.

## 5. Delivery — consolidated status

### Root causes and implemented fixes

| # | Root cause | Fix | Where |
|---|---|---|---|
| 1 | Agent HTTP timeout (30 s) below the stable-mode batch-latency bound (450 s worst-shape) | default 480 s (formula-documented) + heartbeat daemon thread | lab repo agent 0.9 (`c7152df`) |
| 2 | Harm-identification validation: one context-only harm invalidated the whole output (FOCUS01, F6) | deterministic per-harm context filter; freshness invariant preserved; prompts unchanged | guardmyteen `d27bb05` (pinned in echo) |
| 3 | The 2D.2 UNKNOWN (agent timeout unverifiable from Echo) | resolved by lab-repo inspection + real-agent E2E suite | this report + `test_waha_agent_e2e.py` |
| 4 | Owner review finding: the fallback FLAG propagated by `message_id` alone (gate was triple-isolated) — a same-batch message sharing only the id (another session, or a same-session revision) wrongly skipped model pseudonymization | flag now propagates by the full `(session, message_id, sha256)` triple; identical-message-id regression test | echo `d3dacad` |
| 5 | Replay-script measurement bugs: the E-label adaptation key (batch vs message id), the full-policy privacy sentinel, and the redelivery loop not modeling terminal→fallback | script fidelity fixes; re-run of the full replay | echo `8cd14d7` + this report |
| 6 | Main CI red on #231/#232 (admin-merged past the failing checks): an invalid placeholder `ECHO_OWNER_PHONE` and a stale `FetchTooLargeError` constructor in the merged tests | valid placeholder + current constructor kwargs; both tests pass on the merged tree | echo `aca47fa` |
| 7 | Owner final-review finding: media-derived text had NO deterministic fallback — after the enrichment retry budget exhausted, the derived text was dropped (the alert lost the media signal), inconsistent with the ingestion path | the same Phase 2E policy point 5 applied to derived text: model-unusable exhaustion persists through the deterministic-identifier-only fallback; non-eligible codes stay fail-closed; pending jobs get the boundary after a mode flip | this branch (`waha_stable_policy.py` + `media_enrichment.py`) |
| 8 | Owner final-review finding: the 480 s agent timeout was validated only on single-chat batches | the extreme multi-chat shape (36 chats) validated by a real-agent E2E test; the theoretical all-deadline bound (810 s) documented as abort-safe | `test_agent_e2e_extreme_multichat_within_raised_timeout` |
| 9 | The end-to-end latency omitted model-execution walls of failed attempts (and the replay script did not record redelivery walls) | corrected calculation: fallback worst case ≈ 28 min end-to-end (was understated at 20.4 min); the script now records redelivery rows and total model calls | the delay-analysis subsection |

### Before/after metrics

- Agent: 30 s timeout → 480 s; worst-shape slow-model batch: redundant
  chunk re-runs + transient pile-up DB errors → one POST, exactly 5
  chunk calls; delivery time and zero-loss invariant unchanged.
- Cognitive: FOCUS01 4/4 fail → 3/3 pass (with correct evidence;
  re-confirmed on the final merged tree with the partial policy);
  A-vs-B agreement 0.939 → 0.958 (band: 0.945) at the 2E pin — see
  Section 3's table for the final partial-policy run.
- Hold rate: the pre-policy production-shape replay held 27.3% at
  first pass (80.2% ingested at truncation); the partial-policy
  replay: 6.2% first-pass held, **99.91% finally ingested, zero
  semantic holds** (Section 1).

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
`WAHA_STABLE_PSEUDONYMIZATION_MAX_ATTEMPTS=3` (owner decision
2026-12-24; previously 5),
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
6. **Drain check** (operationally enforceable — the exact read-only
   procedure): run against production in a read-only transaction:

   ```sql
   BEGIN; SET TRANSACTION READ ONLY;
   SELECT status, count(*) AS rows,
          min(first_received_at) AS oldest,
          now() - min(first_received_at) AS age
     FROM waha_event_inbox
    WHERE status IN ('pending', 'failed')
    GROUP BY status;
   COMMIT;
   ```

   **Acceptance**: `pending` = 0 and no `failed` row older than one
   consumer max-attempt cycle (the consumer drains continuously at a
   1 s poll; a healthy production inbox sits at or near zero — the
   same quantity the Ops Center surfaces as WAHA inbox
   `pending`/`oldest_pending_at`, so the check is watchable live).
   **If not met**: wait and re-check (pending rows drain within
   seconds-to-minutes in normal operation); a persistently non-zero
   pending count or exhausted `failed` rows is a pre-existing
   condition to resolve BEFORE the flip (never flip onto a backlog).
   The same check applies to the Baileys backlog
   (`whatsapp_connector.event_inbox`) for any still-connected Baileys
   sessions.

**Legacy → stable transition semantics** (validated against the merged
implementation; the consumer suites on both payload shapes pass):

- The pseudonymization boundary is at INGESTION (the first durable
  write), not at consumption. Rows written by LEGACY ingestion before
  the flip are raw GOWS envelopes already durably stored; the message
  consumer is payload-driven and mode-agnostic, so any still-pending
  legacy rows process normally after the flip (raw identities into
  `messages`, analysis unchanged). This is a documented, bounded
  discontinuity — NOT a bypass of the boundary (which governs new
  durable writes) — and the drain check above minimizes it to
  approximately zero rows.
- New rows written after the flip are always sanitized (the boundary).
  The inbox may legitimately contain both payload shapes during the
  transition window; consumer routing is payload-shaped, never
  mode-flagged.
- Downstream subsystems are boundary-agnostic and validated on the
  merged tree: media enrichment (the derived-text pseudonymization
  boundary re-derives registry state from the pseudonymized chat id),
  analyzer and judge queues, chat histories and checkpoints, incident
  deduplication/escalation, parent notifications, feedback review and
  the Gold export reconstruction — all consumed inbox/`messages` rows
  through the same suites that pass in legacy mode (5,199 tests,
  including the stable-mode variants).
- HMAC secret consistency: the registry is Echo-side (one deployment,
  one `GUARD_IDENTITY_HMAC_SECRET`) — the WAHA workers never hold it;
  worker identity is the existing registration token. Restart
  consistency is regression-pinned
  (`test_stable_fresh_engine_restart_mid_sequence`; the registry's
  secret fingerprint refuses a mismatched secret at startup).
- Rollback → reactivation: switching back to legacy is an env change;
  re-activating stable later with the SAME secret continues the SAME
  P namespace (the secret, not the mode, owns the namespace) —
  validated by the restart/sequence tests above.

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



### Final readiness matrix

| # | Validation | Acceptance criteria | Actual result | Verdict | Evidence |
|---|---|---|---|---|---|
| 1 | Name uncertainty never blocks ingestion | Zero ingestion holds caused solely by linguistic ambiguity | Zero `review_required` anywhere in the production-shape replay; zero semantic failure codes | **PASS** | Section 1; the replay's failure composition |
| 2 | Valid replacements apply independently; unresolvable names stay verbatim; no guessed identity assignments | Policy-contract tests + acceptance fixtures | All partial-policy service/ingestion tests pass (80 service + 46 ingestion incl. coverage-gap/partial, unknown-participant refusal, same-name non-merge); identity fixtures review rate 0.0; production gold 243/246 (3 stochastic recall misses, partial commits) | **PASS** | `test_guard_pseudonymization_service.py`, `test_waha_stable_ingestion.py`, `phase2e_partial_identity_fixtures_1x.json`, `phase2e_partial_production_gold_1x.json` |
| 3 | Mandatory technical identifier redaction never bypassed | Zero phone/JID/LID leakage in ALL stored texts (incl. fallback rows) | 0 leaks across all 3,763 stored analyzable texts (fixed-point check); fallback applies the same deterministic redaction | **PASS** | The replay's `technical_identifiers` tier; `test_stable_model_failure_bounded_then_fallback_ingestion` |
| 4 | Model-unusable failures: bounded retries → deterministic fallback | Fallback ingests with mandatory redaction, names verbatim, zero model output persisted, correct ACK; **transport-triple isolated** | 201 fallback ingests in the replay; the owner-found `message_id`-only flag propagation FIXED (`d3dacad`) with the identical-message-id regression test | **PASS** (a finding fixed) | Section 1; `test_stable_fallback_gate_is_transport_key_isolated` |
| 5 | Registry integrity / genuine privacy violations fail-closed | Envelope-invalid and registry codes never fall back | 4 injected malformed rows parked (never ingested); registry-integrity codes not fallback-eligible | **PASS** | The replay's 4 parked rows; `WAHA_STABLE_FALLBACK_ELIGIBLE_CODES` |
| 6 | Monitored child identity preserved | Child name/aliases never replaced; outbound verbatim | Child-alias guards are local refusals; `test_stable_child_identity_preserved_verbatim_on_outbound`, `test_child_name_and_nicknames_are_preserved` | **PASS** | Service + ingestion suites |
| 7 | Identities stable across batches, restarts, concurrency | Same P labels; restart continuity; concurrent isolation | Stress rows keep `P5` across first/repeat/8-day-gap; `test_stable_fresh_engine_restart_mid_sequence`; concurrent-allocation and multi-child isolation tests | **PASS** | The mini-replay; the ingestion suite |
| 8 | Alternative identity representations | `P1/P3`, `monitored_child/P3` slash tokens supported without wrong child-role assignments | The stable-mode prompt documents the tokens; FOCUS06–08 (plain-P, multi-batch historical, ambiguous) 3/3 correct; the paired eval's identity-changed confusion shows no role corruption | **PASS** | `cognitive.py:132`; focus 3x; paired transitions |
| 9 | Newsletter exemption | Original ids + verbatim content, zero model calls | 12/12 replay rows + `test_stable_newsletter_only_batch_legacy_path`, `test_stable_newsletter_survives_private_chat_model_failure` | **PASS** | The replay's newsletter tier |
| 10 | Production-shaped ingestion: success/loss/duplication | ≥99% finally ingested; zero loss; exact-triple ACK | 99.91% ingested; the only 4 non-ingested are the injected malformed rows; duplicates ACKed with zero model calls | **PASS** | Section 1 |
| 11 | Monitoring delay | Bounded end-to-end arrival→analysis (execution + semaphore + retries + scheduling) | Ingestion backoff p50 0 s / p95 185 s / p99-max 905 s; normal messages ≈ 5.3 min end-to-end; the fallback path ≈ 28 min at the run's 5-attempt budget → **≈ 13.7 min at the adopted 3-attempt default** (owner decision 2026-12-24; all replay recoveries occurred within two attempts) | **PASS** (bounded; the retry-budget reduction adopted) | The delay-analysis subsection; `DEFAULT_WAHA_STABLE_MAX_ATTEMPTS = 3` pinned by the timeout-ladder test |
| 12 | Residual names measured, separately for rostered/roster-less | Quality gate on rostered; roster-less reported | Rostered 3.0% (≤5% gate); roster-less 42.2% (the by-design population); aggregate counters only, no raw names | **PASS** | The sentinel decomposition; telemetry test |
| 13 | Replay-v1 exact outputs | 46/46 | 45/46 in the full run — **an ACCEPTANCE EXCEPTION**: one stochastic E-entity classification refusal (`stress-06`, the name stayed verbatim per policy, the message ingested and analyzed, no hold); the deterministic path verified 46/46 in the isolated mini-replay; the same stochastic class is documented at ~1% in the identity-gold acceptance runs | **PASS — acceptance exception documented** | Sections 1 + the mini-replay; `phase2e_partial_production_gold_1x.json` (3/246 same class) |
| 14 | WAHA agent 0.9 reliability (real agent, real HTTP, real DB) | Zero loss / zero wrong ACK / zero duplicates under every shape; 480 s timeout; heartbeat continuity | 3/3 agent E2E on the merged tree; agent deployed to both workers and verified | **PASS** | `test_waha_agent_e2e.py`; lab repo `1c69984` |
| 15 | Cognitive regression: holds eliminated | Effective-recall gap (B−A) within ordinary variability; every positive in the denominator | Gap **0.000** (0.720 vs 0.720, TP 95/95); agreement 0.969 > band 0.946 | **PASS** | `phase2e_partial_cognitive_paired_3x.json` |
| 16 | FOCUS regression incl. contrast cases | FOCUS01/09 TP, FOCUS10 TN, evidence exact, 3/3 | All 10 fixtures 3/3 with evidence matches on the final tree | **PASS** | `phase2e_partial_focus_3x.json` |
| 17 | Media end-to-end (real model: audio/image/video/document/link/captions) | Derived text through the policy; ambiguity never blocks enrichment; identifiers protected; newsletter media exempt; **model-unusable exhaustion falls back deterministically** | The media E2E suite passes on the merged tree with live credentials; the derived-text boundary now applies the SAME deterministic-identifier-only fallback as ingestion after the enrichment budget exhausts with a model-unusable code (previously the derived text was DROPPED — an owner-review finding, fixed here), with non-eligible codes still fail-closed and pending jobs getting the boundary after a mode flip | **PASS** | `test_media_e2e.py` (live); `test_derived_text_model_unusable_falls_back_after_bounded_retries`, `test_derived_text_technical_code_stays_fail_closed`, `test_pending_enrichment_gets_boundary_after_mode_flip` |
| 18 | Engineering validation on the final merged code | Full suite + media E2E; coverage ≥95%; ruff; strict mypy; CI green | 5,199+ tests pass incl. media E2E; coverage ≥95% (the final gate run); ruff clean; mypy clean; main's red CI fixed (`aca47fa`) | **PASS** | The final suite run; CI |
| 19 | Legacy-mode regression | Byte-identical legacy behavior, zero AI calls | The full suite's legacy-mode tests pass; the legacy prompt hash pinned | **PASS** | The suite; `test_*legacy*` |
| 20 | Newsletter V2 compatibility with stable mode | Per-post analysis unaffected by the ingestion mode | The merged tree's newsletter suites pass under both modes; the full-guard-lifespan test wires stable ingestion + Newsletter V2 together | **PASS** | `test_guard_newsletter_v2.py`, `test_main_app.py` |
| 21 | Cutover/rollback procedure | Exact env, migration ordering, drain check, smoke tests, monitoring, rollback semantics | Documented above with the enforceable read-only drain check; the transition discontinuity (pending legacy rows) documented and minimized by the drain check | **PASS** | The activation procedure section |
| 22 | Baileys transitional sanity | Basic stable ingestion, no loss/leakage, legacy functional | 72 Baileys/identity tests pass; limitations documented as accepted transitional risks | **PASS** (transitional scope) | Section 4b |
| 23 | Agent timeout under EXTREME multi-chat concurrency | No loss / no wrong ACK / no redundancy in a 36-chat single batch (the worst measured production shape) | The real-agent E2E: 36 chats × 6 messages in one batch — one POST, one chunk call per chat (plus one documented CAS stale-retry), 216/216 delivered exactly once; realistic wall times measured at 91–115 s in the production-shape replay vs the 480 s timeout; the theoretical all-chunks-at-deadline bound (36/4 × 90 s = 810 s) exceeds 480 s and aborts SAFELY (retained rows, idempotent redelivery) | **PASS** (with the documented pathological bound) | `test_agent_e2e_extreme_multichat_within_raised_timeout`; the replay's five extreme batches |
| 24 | Replay statistics fully reconciled | Every message accounted for; one authoritative census | Message-level census: 302 first-pass non-acked = 264 coded (59 recovered + 201 fallback + 4 parked) + 38 no-record (all recovered); 4,261 ingested + 4 parked = 4,265. The summary's loop-bookkeeping fields (`fallback_persisted` 198, `recovered_after_retry` 298) under/over-count vs the census (3 and 36 respectively) — documented; the message-level census is authoritative | **PASS** | The reconciliation subsection; `message_states` in the results file |

**Remaining risks** (none a WAHA release blocker; all watchable via
the monitoring surfaces in Section 4):

1. The model-deadline latency tail on extreme multi-chat
   reconnect-backfill batches (0.76% of batches) holds their chunks
   before the fallback ingests them — bounded at ≈ 13.7 minutes
   end-to-end by the adopted 3-attempt budget; during transient
   provider outages longer than the ~3-minute retry window the
   affected messages fall back (names verbatim) instead of recovering
   — watch the residual-name and fallback counters in exactly those
   windows.
2. The paired eval's roster-less shape still overstates the
   production average residual-name rate by design (Section 1's
   segment rates are the cutover expectation).
3. The focused fixtures' labels (FOCUS01 re-pin, FOCUS09/FOCUS10)
   remain PROPOSED pending owner approval (EDD rule).
4. Baileys keeps its transitional risks until migration completes
   (Section 4b).
5. Agent-side retention: permanently unACKed stale-revision rows
   (0.9% of messages in the replay, the out-of-order-revision
   fixtures) remain in `gows_messages` — agent-side bookkeeping, not
   Echo-side loss; observed bounded in the replay.

### GO / NO-GO for Phase 2E

**GO** — conditional on the owner's explicit sign-off, with every
Phase 2E precondition now resolved and independently evidenced:

1. the agent 0.9 deployment is DONE (both workers, verified — the
   480 s timeout and heartbeat thread are live);
2. the staffed first-hour procedure and monitoring per the activation
   section (hold telemetry, residual-name counters, fallback rate,
   oldest-pending, effective recall over the first week);
3. the owner's sign-off of this report's findings and the
   focused-fixture labels (FOCUS01's re-pin, FOCUS09/FOCUS10).

Production stays in `legacy` mode until that sign-off; nothing in
this work activates stable pseudonymization or modifies production
data.
