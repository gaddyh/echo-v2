# NewsletterAnalyzer — Production Integration Plan

**Date:** 2026-12-13
**Status:** Plan for approval. No implementation, no merge, no deploy.
**Base:** latest `main` (`a243378`, "Replace dynamic cache breakpoints with
static-prefix caching (#197)") — all file:line references verified against
that tree.
**Inputs:** `RISK_BASED_MONITORING_INVESTIGATION_2026-12-13.md` (production
investigation), `tests/evaluation/guard/NEWSLETTER_ANALYZER_EDD_2026-12-13.md`
(PoC EDD), `NEWSLETTER_SECURITY_FREQUENCY_EDD_2026-12-13.md` (scheduling
safety), `NEWSLETTER_EXPOSURE_EDD_2026-12-13.md` (why Exposure is not the
path), plus the mandatory docs (`docs/engineering-procedures.md`,
`docs/architecture/guard.md`, `docs/architecture/whatsapp-ingestion.md`,
`tests/evaluation/guard/README.md`, `docs/operations/ai-costs.md`,
`docs/operations/ops-center.md`).

**Evidence classification** (repo policy): [F] verified fact (code/DB/EDD
measurement), [E] estimate, [H] hypothesis, [U] unknown. Note: the PoC
artifacts (`tests/evaluation/guard/newsletter_analyzer.py`,
`newsletter_gold_synthetic.json`, `run_newsletter_edd.py`, the three
newsletter EDD docs) are currently **untracked working-tree files** — step 0
of the sequence commits them.

**Design principle:** one cohesive, minimal integration through the existing
Baseline B pipeline — same worker, same scheduler, same incident tracker,
same judge outbox, same Ops Center — a third analyzer behind one feature
flag. No new subsystems, no parallel evaluation or dashboard infrastructure.

---

## 0. Executive summary

The PoC validated a minimal channel-content analyzer: 10/10 on the sole
historical newsletter incident (Security 2/10, Exposure 0/24), 18/19 on the
synthetic suite with zero false positives, $0.000137/analysis, 1.4 s median
latency [F]. Production integration is a **routing change inside the
existing Baseline B worker**, not a new pipeline:

| Concern | Approach |
|---|---|
| Routing | `chat_id.endswith("@newsletter")` branch in `GuardSimpleAnalysisWorker._process_locked` → new slim `GuardNewsletterProcessor` (no child-role/identity semantics) |
| Scheduling | Newsletter-specific quiet period (3600 s default) at the single existing arming point in `ChatIngestionService.ingest_message`; all caps/day-boundary/backlog guarantees inherited unchanged |
| Persistence | New `guard_newsletter_assessments` table (exposure-precedent), committed atomically with its judge outbox job and checkpoint, mirroring `commit_batch_outcome` |
| Incidents | `alert_type='newsletter'` in the existing `alerted_incidents` + `IncidentTracker` + `IncidentMatcher` (NEW/SAME/ESCALATION unchanged); new interaction-neutral 360dialog template |
| Judge | `guard_type='newsletter'` in the existing `GuardJudge`/outbox/sampling machinery; verdict + failure categories + binary correction, no child-role |
| Observability | Third arm in existing Ops Center sections and agreement matrices; `operation='guard_newsletter'` in the AI usage ledger |
| Rollout | One master flag `GUARD_NEWSLETTER_ANALYZER_ENABLED` (default `false`); all schema changes additive/nullable |

Estimated cost at the recommended 20% judge sampling: ≈ **$125/mo @1k
children, $873/mo @7k** (analyzer + judge, list price), vs ≈ $590/$4,100 for
current Security-on-newsletters — ≈ 79% reduction with strictly better
measured detection on the one real incident [E].

---

## 1. Current architecture (verified)

### 1.1 Ingestion → scheduling

- `ChatIngestionService.ingest_message`
  (`src/echo_v2/services/chat_ingestion.py:101-269`): excluded chats skip at
  `:123-128`; `is_group` from provider flag or `@g.us` suffix (`:132-134`,
  **`@newsletter` ⇒ not group**); guard eligibility via active
  `guardian_child_links` (`:136-146`); `AnalysisTarget.GUARD` vs `WFM` at
  `:162` (WFM untouched by this plan).
- **Scheduling arming point** — the only place `next_analysis_at` is computed
  on the production path: `:163-167` —
  `next_analysis_at = message_time + GUARD_SIMPLE_QUIET_PERIOD_SECONDS`
  (default 300 s), reason `"fixed_parent_attention_quiet_period"`.
- Persistence `PostgresIngestionRepository.ingest_if_new`
  (`src/echo_v2/persistence/postgres_chat.py:807-936`): message insert + upsert
  of `guard_chat_state` keyed `(child_user_id, chat_id)`;
  `next_analysis_at = COALESCE(existing, new)` — **earliest deadline wins**;
  a later message never extends an armed deadline, so worst-case per-message
  delay = Q [F]. Eager media enrichment at `chat_ingestion.py:248-265`
  (unchanged; 99% of channel media is terminally unavailable — costs nothing).
- Worker selection: `PostgresGuardChatStateRepository.list_due`
  (`src/echo_v2/persistence/postgres_guard.py:743-759`) —
  `next_analysis_at <= now AND activity_version > last_analyzed_version`,
  `ORDER BY next_analysis_at LIMIT n`.

### 1.2 Worker processing (Baseline B)

- `GuardSimpleAnalysisWorker` (`src/echo_v2/services/guard_simple_worker.py`):
  `run_once` (`:213-249`) → per-chat advisory lock → `_process_locked`
  (`:317-540`): `processor.process_with_context(..., include_exposure=... and
  chat.is_group)` at `:324-331` (the group-only Exposure gate — newsletters
  never get Exposure today); `assessment.chat_type` stamped `"group"/"private"`
  at `:363-365`; atomic `commit_batch_outcome` (`:394-407`); incident
  evaluation (`:428-486`); telemetry (`:496-539`); judge jobs
  (`_make_judge_job` `:542-585`, `_sampled` `:943-949` — SHA-256 uniform
  over `f"{guard_type}:{sample_key}"`, decision-independent).
- `GuardSimpleProcessor._process_internal`
  (`src/echo_v2/services/guard_simple_processor.py:148-328`): builds the
  window, runs the Security analyzer, then applies **Security-specific
  semantics**: empty-context null (`:247-252`), identity gate
  (`identity_verified and child_name` else null, `:253-262`), child_role,
  media-deferral null (`:243-246`). Exposure runs only for
  `chat_type == "group"` (`:339`).
- Window build `SimpleGuardConversationBuilder.build`
  (`src/echo_v2/services/guard_conversation.py:234-404`): ≤40 oldest pending
  (`GUARD_MAX_NEW_MESSAGES`), cut at first local-day change
  (`_same_day_prefix` `:411-419`), ≤50-message same-day window ending at the
  batch boundary (includes processed same-day context), out-of-order
  straggler re-anchoring (`:282-310`), link/YouTube enrichment overlay
  (`:322-327`), sender labels (`resolve_sender_labels` `:46-124`).
  **`chat_type` is mapped inline twice** (`:256`, `:384`):
  `"group" if chat_id.endswith("@g.us") else "private"` — newsletters are
  labeled `"private"` today.
- Checkpoint/backlog: `_advance_checkpoint_in_session`
  (`src/echo_v2/persistence/postgres_guard_simple.py:573-657`) — marks
  `guard_processed_at` only after all analyzer results persist; remaining
  pendings re-arm immediately (`bounded_batch_backlog`); drained chats clear
  their schedule. Failure backoff +300 s (`guard_simple_worker.py:261-288`)
  prevents queue starvation. Launched as an in-process asyncio task
  (`src/echo_v2/app/main.py:1905-1907`) when `GUARD_SIMPLE_ENABLED`.

### 1.3 Persistence / incidents / notifications

- Security and Exposure assessments are **separate tables** distinguished by
  table, not a discriminator: `guard_simple_assessments`
  (`src/echo_v2/persistence/orm.py:1115-1186`, incl. `child_role` CHECK) and
  `guard_exposure_assessments` (`orm.py:1189-1247`). There are **no Postgres
  ENUM types anywhere** — constrained values are `Text` + `CHECK` [F];
  adding a type value = drop/re-add CHECK constraints in a migration.
- `alerted_incidents` (migration `0057`, `orm.py:2028-2073`):
  `alert_type` CHECK `IN ('security','exposure')`; matching key
  `(child_user_id, chat_id, alert_type)`; `IncidentTracker`
  (`src/echo_v2/services/incident_tracker.py`) implements idempotency by
  assessment, auto-close after 24 h, LLM `IncidentMatcher` (NEW/SAME/
  ESCALATION), NEW → one `scheduled_actions` row per guardian
  (`request_id=guard-incident:{id}:{guardian}:v1`); ESCALATION bumps
  `notification_version`.
- Notifications are 360dialog WhatsApp **templates**: payload in
  `IncidentTracker._build_payload` (`:806-874`, hardcoded security/exposure
  branches); kinds `guard_parent_attention` / `guard_exposure_alert`;
  fixed copy never claims the child read/interacted — only `{{2}}` (the
  analyzer summary) could. Feedback quick-replies
  (`guard:feedback:{action_id}:yes|no`) on the v2 templates.
- Parent feedback: `guard_parent_feedback(_events,_review_jobs)` with
  `guard_type` CHECK `('security','exposure')`; negative feedback → LangSmith
  review loop; review context reconstructed from the judge snapshot or the
  assessment's stored window (hash-verified).
- Retention: no automated retention for messages/assessments/incidents
  (indefinite while account exists); judge evaluations 30 d; account
  deletion via `users.id` FK CASCADE + explicit `alerted_incidents` delete in
  `scripts/remove_user_cleanly.py` (that table's child_user_id has no FK).

### 1.4 Judges

- `GuardJudge` (`src/echo_v2/services/guard_judge.py`): `guard_type`
  `Literal["security","exposure"]`; prompts + version constants in-file;
  request = `{production_analyzer_policy, production_analyzer_input,
  production_analyzer_output}` with static-prefix cache breakpoint;
  verdict `correct/incorrect/uncertain` + failure categories +
  `expected_correction` (Security v5 adds the operational-deferral
  contract).
- Outbox `guard_judge_evaluations` (`orm.py:1250-1331`, migration `0072`,
  CHECK `guard_type IN ('security','exposure')`): enqueued in the same
  transaction as the assessment; claim/lease/retry; per-evaluation
  `judge_prompt_version`, tokens, cost, price_version.
- Sampling: per-guard env rates `GUARD_{SECURITY,EXPOSURE}_JUDGE_SAMPLE_RATE`
  (default 1.0; **observed effective judged share ≈81-85%** Dec 8+ [F]),
  uniform, decision-independent, decided at job creation.
- Human validation: `guard_review_samples` (migration `0078`) — stratified
  frame over judged evaluations (any-true 100%, false/false at
  `GUARD_REVIEW_SAMPLING_FF_RATE` 0.05), blind Ops Center review,
  `population_projection` for future PPI. `guard_review_samples.guard_type`
  CHECK is two-valued. Agreement matrices in
  `GuardJudgesService` (`src/echo_v2/services/guard_judges_service.py`:
  `_CANDIDATE_FROM` `:66-73` two-way LEFT JOIN, loops `for name in
  ("security","exposure")` at `:375` and `:466`).

### 1.5 PoC state (untracked, to be committed and promoted)

- Analyzer: `tests/evaluation/guard/newsletter_analyzer.py` —
  `NewsletterAnalyzer`, prompt `newsletter-poc-v1`, output
  `{parent_should_know: StrictBool, reason: StrictStr,
  evidence_message_ids: [StrictStr]}` with strict evidence validation
  (dup/unknown/true-without-evidence/false-with-evidence all rejected);
  reuses `build_conversation_payload(include_enrichment_status=True)`,
  `guard_analyzer_budgets` constants; gpt-6-luna.
- Gold: `tests/evaluation/guard/newsletter_gold_synthetic.json` — 19 cases
  (10 positive / 9 negative), Hebrew, labels fixed pre-run. Known FN: P08
  drug-purchase link (0/5) — pre-registered taxonomy-scope gap.
- Runner: `tests/evaluation/guard/run_newsletter_edd.py` — incident replay
  (byte-verified against the production judge snapshot) + 19×5 suite.
- No newsletter code exists anywhere under `src/` [F].

---

## 2. Analyzer contract (user §1)

### 2.1 Contract completion — taxonomy

Production prompt `newsletter-v1` (bump from `newsletter-poc-v1`) extends the
`true` categories in `tests/evaluation/guard/newsletter_analyzer.py:58-66`
(the future `src/echo_v2/services/guard_newsletter_analyzer.py`) with the
three requested categories, written as boundary-explicit policy lines:

1. **Drug-purchase solicitations** — offers/links to purchase drugs or
   controlled substances (closes the pre-registered P08 gap).
2. **Harmful gambling promotions** — gambling/betting promotions directed at
   or attractive to minors.
3. **Scams and fraudulent solicitations targeting children** — fake prizes,
   phishing, financial fraud aimed at minors.

Each addition carries its negative boundary inline (consistent with the
existing style: "Return false for ordinary news … even when the subject is
sensitive"): news *coverage* of drugs/gambling/scams, fraud-awareness PSAs,
and educational content remain `false`; ambiguity remains `false`.

Also add to the prompt (part of the same version bump, before any run —
pre-registered, no mid-EDD tuning):

- **No-interaction clause**: the summary/reason must never state or imply
  that the child read, opened, clicked, or interacted with the content
  (supports §4's notification requirement).
- Privacy lines already present (no child names, no quoting, Hebrew reason)
  are kept verbatim.

### 2.2 Field contract

Production LLM output (`NewsletterLLMOutput`):

```python
parent_should_know: StrictBool
summary: StrictStr      # NEW vs PoC — parent-facing, Hebrew
reason: StrictStr       # internal
evidence_message_ids: list[StrictStr]
```

**One field is added vs the PoC, and it is demonstrably required by existing
production infrastructure** (the user's stated bar):
`IncidentTracker._evaluate` takes `summary` and `reason` separately
(`incident_tracker.py:208-214`), the notification template body param `{{2}}`
carries the summary (`_build_payload :836-841`), and `MatcherAssessment`
requires both (`incident_matcher.py:54-55`). The PoC had no notification
path, hence no summary. Everything else stays minimal: no child_role, no
category, no severity, no history. Deterministic validation rules are
unchanged from the PoC (including `false` ⇒ empty evidence, which is stricter
than Security — keep it).

Model: **gpt-6-luna** for initial production (per decision); cheaper-model
optimization is a separate follow-up EDD (the suite exists; re-run unchanged).

### 2.3 Gold extension and re-run (evaluation-engineering procedure)

- Extend `newsletter_gold_synthetic.json` with positives and **boundary
  negatives** for the three new categories (suggested: drug-purchase link,
  drug-price offer in caption, gambling promotion aimed at teens, betting
  "free coins" link, prize scam, phishing "verify your account" aimed at
  minors; negatives: news coverage of a drug bust, sports-betting regulation
  news, scam-awareness PSA from a news channel, financial-literacy
  education). **Preserve every existing label** — no relabeling.
- Re-run the complete Newsletter suite (`run_newsletter_edd.py` Phase 2,
  5 reps) **and the historical incident replay** (Phase 1, 10 reps) under
  identical conditions (`LANGSMITH_TRACING=false`, gpt-6-luna).
- Pre-registered acceptance criteria (define before implementing, per
  procedure): incident replay 10/10 with correct evidence; suite ≥ 19+new
  case agreement with 0 false positives; every previously-passing case
  stays ≥4/5; every new positive category ≥4/5; 0 execution errors. Report
  per-category results and any regression before merging.
- The historical incident itself is **not** added to canonical Gold (real
  channel content; would require restricted-origin handling and explicit
  authorization). It remains the EDD runner's replay gate for prompt changes.

### 2.4 Production harness integration (replaces the standalone suite long-term)

Fold the Newsletter Gold into the canonical machinery so there is **no
parallel evaluation infrastructure**:

- `src/echo_v2/evals/canonical.py`: extend `VALID_CHAT_TYPES` (`:59`) with
  `"channel"`; add a `newsletter` checkpoint expectation block (single
  boolean expectation + optional evidence-message requirement) with the
  same one-accepted-decision discipline; validation mirrors the exposure
  branch (`:337-341` — "newsletter labels require a channel chat").
- Add the 19+new cases to `tests/evaluation/guard/gold/canonical_v1.json`
  as a `newsletter_content` family (origin `synthetic`, `chat_type:
  "channel"`, child senders absent), one checkpoint per case at the final
  message. Adaptation: `conversation_from_payload` passes `child_name=""`
  (name never serialized) — the natural-names adapter already tolerates
  missing child names.
- New suite `tests/evaluation/guard/test_eval_newsletter_analyzer.py`
  (marker `eval_newsletter`, deselected by default) following
  `test_eval_exposure_analyzer.py`; extend
  `test_eval_runner_isolation_contract.py` and the offline canonical
  contract tests.
- `scripts/sync_guard_datasets.py`: new `echo-guard-newsletter` dataset
  target; README dataset table updated. Gold promotion of production
  candidates continues through the existing review flows.

---

## 3. Deterministic routing (user §2)

**Target:** private → Security (unchanged); groups → Security+Exposure
(unchanged); `@newsletter` → Newsletter exclusively; `@broadcast`/status and
`@bot` → unchanged. Deterministic JID suffix only — no AI classification.

### 3.1 The routing change (smallest identified)

One branch in the existing worker — `GuardSimpleAnalysisWorker`:

- Constructor gains `newsletter_processor: GuardNewsletterProcessor | None`
  (plus judge params, §6). **`None` = flag off = today's behavior,
  byte-identical.**
- `_process_locked` (`guard_simple_worker.py:317-331`), immediately before
  the Security call:

  ```python
  if (self._newsletter_processor is not None
          and chat.chat_id.endswith("@newsletter")):
      return await self._process_newsletter_locked(chat, child_name, started)
  ```

- `_process_newsletter_locked` mirrors `_process_locked`'s skeleton (lock is
  already held): newsletter processor → `_make_judge_job(guard_type=
  "newsletter", ...)` → `commit_newsletter_outcome` (§4) →
  `incident_evaluator.evaluate_newsletter(...)` → same telemetry event name
  with `chat_type="channel"` metadata → same failure backoff and
  `drain_if_no_pending` paths. **No second worker loop, no second queue, no
  scheduler change** — `list_due`, the advisory lock, the checkpoint, and
  the starvation guards are shared.

**Newsletter must replace Security, not run alongside it** — satisfied by
construction: the branch returns before the Security processor is invoked,
and the newsletter commit transaction is the only assessment writer for
these chats. Exposure never runs (never did — group-only gate).

### 3.2 New components

1. **`src/echo_v2/services/guard_newsletter_analyzer.py`** — the PoC
   promoted to production: adds `summary` to the contract (§2.2), version
   constants `newsletter-v1` / `2026-12-XX.1`, `AiUsageRecorder` integration
   (`operation="guard_newsletter"`, chat-scoped `logical_ref`, mirroring
   `SimpleSafetyAnalyzer._record_usage`), `@traceable(name=
   "guard.newsletter.analyzer")`, retry/env wiring like the Security
   analyzer. No prompt caching: the static prefix (861 tokens) is below the
   provider's 1,024-token cacheable minimum [F] — document in
   `ai-costs.md` rather than adding a breakpoint.
2. **`src/echo_v2/domain/guard_newsletter.py`** — `NewsletterAssessment`
   (mirror of `ExposureAssessment`'s shape: no child_role/identity/resolved
   fields; `first_detected_at`/`last_evidence_at` kept).
3. **`src/echo_v2/services/guard_newsletter_processor.py`** —
   `GuardNewsletterProcessor` (~150 lines, deliberately simpler than
   `GuardSimpleProcessor`): reuses `SimpleGuardConversationBuilder`,
   `ChildTimezoneResolver`, the pending-integrity check, the
   media-deferral null (`incomplete_media_evidence` semantics identical),
   and the empty-context null; **omits the identity gate and child_role**
   (content incidents, not interpersonal — the user's explicit
   constraint); passes `child_name=""` into the builder so **no child name
   is ever serialized into a Newsletter LLM input** (privacy improvement
   vs Security; child name is still persisted on the assessment row for
   the notification's `{{1}}`). Output:
   `GuardNewsletterPreparedAnalysis(assessment, conversation)`.
4. **Builder chat-type mapping**: `SimpleGuardConversationBuilder` gains a
   constructor flag `newsletter_channel_chat_type: bool = False`; when
   `True`, the two inline mappings (`guard_conversation.py:256`, `:384`)
   return `"channel"` for `@newsletter`. The newsletter processor's builder
   is constructed with it `True`; the Security processor's builder keeps the
   default, so **when the flag is off (or for any non-newsletter chat) the
   serialized inputs and persisted `chat_type` values are byte-identical to
   today**. The worker's post-hoc stamp (`:363-365`) is not applied on the
   newsletter branch (chat_type comes from the conversation).

### 3.3 Trace summary — every affected hop

| Hop | File:line | Change |
|---|---|---|
| Quiet-period arming | `services/chat_ingestion.py:163-167` | newsletter interval (§4) |
| State upsert (COALESCE earliest) | `persistence/postgres_chat.py:884-936` | none (inherited) |
| Worker selection | `persistence/postgres_guard.py:743-759` | none |
| Worker branch | `services/guard_simple_worker.py:317-331` | routing branch (above) |
| Newsletter processing | new `services/guard_newsletter_processor.py` | new |
| Window build | `services/guard_conversation.py:234-404` | optional channel chat_type flag only |
| Payload serialization | `services/guard_conversation_payload.py:45-53` | widen `Literal`, add newsletter branch |
| Commit | new repo method (§4) | new |
| Incident evaluation | `services/incident_tracker.py:149-206` | `evaluate_newsletter` |
| Judge jobs | `services/guard_simple_worker.py:542-585`, `:997-1002` | widen Literals + branches |
| Wiring | `app/main.py:924-973`, `:550-563` | construct processor/judge, pass flags |

WFM (`AnalysisTarget` branch at `chat_ingestion.py:162`), `@broadcast`,
`@bot`, and the shadow path are untouched by construction.

---

## 4. Scheduling (user §3)

**Use the existing scheduling infrastructure with a newsletter-specific
quiet period of 3600 s — one conditional at the single arming point:**

```python
# chat_ingestion.py, inside the guard_simple_enabled branch (L163-167)
quiet = (
    self._newsletter_quiet_period
    if (self._newsletter_routing_enabled and event.chat_id.endswith("@newsletter"))
    else self._guard_simple_quiet_period
)
```

with `GUARD_NEWSLETTER_QUIET_PERIOD_SECONDS` (default 3600) and
`GUARD_NEWSLETTER_ANALYZER_ENABLED` threaded through
`ChatIngestionService.__init__` and `main.py:550-563`.

Everything the user asked to preserve is inherited unchanged because nothing
else changes:

- **40/50 caps, message-count triggers, backlog draining, local-day
  boundaries, eventual processing**: all live in the window builder
  (`guard_conversation.py`) and the checkpoint
  (`postgres_guard_simple.py:573-657`), which the newsletter branch reuses
  verbatim. Scheduling is purely deadline-based; there is no separate
  message-count trigger to preserve.
- **Max 60-minute delay**: earliest-deadline-wins COALESCE means the first
  message of an armed schedule is analyzed ≤ Q after arrival; later messages
  never push the deadline out. The frequency EDD simulated exactly this
  arithmetic over 7 days of real traffic: **100% coverage, 0 cap-bound
  windows, delay bounded at Q, max sustained rate 29 msgs/hour/chat** [F].
  With `list_due` polling every 10 s, worst-case end-to-end ≈ Q + ~10 s +
  analyzer latency (1.4 s median).
- **Midnight**: `_same_day_prefix` cuts the batch at the first local-day
  change; a 23:30 burst analyzed at 00:30 is still built from that local
  day's messages; the new day starts fresh; backlogs drain first
  (previous-day context, then new day).
- **Continuous traffic**: sustained high-volume channels cap at 40
  new/50 context per batch and drain via `bounded_batch_backlog` — identical
  to today, only the arming interval differs.
- **Worker restarts**: `next_analysis_at` is durable in `guard_chat_state`;
  the worker re-polls every 10 s after restart. Nothing in-memory.
- **Enrichment delays**: link enrichment runs in the window build
  (unchanged); pending media enrichments keep the existing
  incomplete-media null + idempotent retry (same input hash ⇒ no new row);
  terminal-unavailable media (99% of channel media) proceeds on text
  evidence — all inherited semantics.
- **Previously scheduled Security jobs**: when the flag turns on, chats
  already armed at 300 s run their pending batch **under the new routing**
  (the branch is at processing time) and re-arm at 3600 s; a batch
  mid-flight under the advisory lock when the flag flips completes under
  Security, and the next batch routes to Newsletter. No starvation: nothing
  is cancelled, only future arming changes.

New/extended tests: ingestion arms 3600 s only for `@newsletter` under the
flag; flag-off arming is byte-identical; COALESCE earliest-deadline
behavior; day-cut and backlog-drain behavior is covered by the existing
processor/checkpoint tests plus a newsletter-branch E2E.

---

## 5. Persistence and incident lifecycle (user §4)

### 5.1 Assessment persistence — new table, exposure precedent

**New table `guard_newsletter_assessments`** (migration `0080`, additive),
mirroring `guard_exposure_assessments` (`orm.py:1189-1247`):
`id` (uuid, default `gen_random_uuid()`), `child_user_id` (FK→users
CASCADE), `connection_id` (FK CASCADE), `chat_id`, `chat_type` (=
`"channel"`), `chat_name`, `timezone`, `window_start/end`,
`parent_should_know` (nullable bool — operational nulls only),
`summary`, `reason`, `evidence_message_ids` (JSONB), `input_message_ids`
(JSONB), `input_content_hash`, `model`, `prompt_version`,
`analyzer_version`, `truncated`, `omitted_message_count`, `diagnostics`
(JSONB), `created_at`, `first_detected_at`, `last_evidence_at`. Indexes
mirroring the exposure lookups (child+chat+created_at; child+chat+window).

**Justification for a new table** (vs a discriminator on
`guard_simple_assessments`): (1) the repo convention is per-analyzer tables
— Security and Exposure are already separate, and every downstream join
(judges service CTE, ops queries, review-context resolver) selects by table
per `guard_type`; (2) the Security table's `child_role` CHECK and identity
columns are exactly the semantics Newsletter must not be forced into; (3)
account-deletion CASCADE comes free via the FK; (4) no nullable-column
sprawl on the Security table. **No new column/enum on existing tables is
introduced for assessments.**

New repository `PostgresGuardNewsletterAssessmentRepository`
(`src/echo_v2/persistence/postgres_guard_newsletter.py`) with
`commit_newsletter_outcome(...)`: newsletter assessment + newsletter judge
outbox job + checkpoint advance in **one transaction** (reusing
`_advance_checkpoint_in_session` and the unchanged-retry dedup by
(child, chat, window ids, `input_content_hash`) — the atomic-commit and
idempotent-retry invariants from `docs/architecture/guard.md` are replicated
exactly), plus `save/list/drain_if_no_pending` mirroring the exposure repo.
Persistence integration test under `tests/persistence/`.

### 5.2 Incident Tracker

- `evaluate_newsletter(assessment, assessment_id)` on `IncidentTracker`
  (mirrors `evaluate_security` `incident_tracker.py:149-167`; gate:
  `parent_should_know is not True` ⇒ `"not_parent_attention"`); extend the
  `IncidentEvaluator` protocol (`guard_simple_worker.py:97-114`).
- Matching/dedup: existing `(child_user_id, chat_id, alert_type)` key with
  `alert_type='newsletter'` — one incident stream per channel; NEW/SAME/
  ESCALATION semantics, idempotency-by-assessment, LLM matcher
  (`MatcherAssessment.from_newsletter` — ~10 lines), 24 h auto-close and
  30 d recurrence linking all inherited unchanged. A channel posting
  harmful content daily yields SAME-merges while active and linked
  recurrences after close — semantically right for content incidents.
  Confirm 24 h close is acceptable (decision point).
- **Content vs interpersonal**: the incident `summary`/`severity_summary`
  carry the analyzer's content-focused summary; no child-role fields exist
  on the newsletter path anywhere (assessment, matcher, tracker).
- Migration `0080` widens `alerted_incidents.alert_type` CHECK to
  `('security','exposure','newsletter')` (drop/re-add constraint;
  backward-compatible — no data change).

### 5.3 Parent notification delivery

- Third branch in `IncidentTracker._build_payload` (`:821-874`): kind
  `guard_newsletter_alert`, template from
  `GUARD_NEWSLETTER_ALERT_TEMPLATE_NAME` (default `guard_newsletter_alert_he`),
  language `he`, body params `[child_name, summary]` with the channel name
  prefixed to the summary (mirroring the exposure pattern that prefixes
  `chat_name:`).
- **New 360dialog template with interaction-neutral fixed copy**, e.g.
  header "עדכון על תוכן בערוץ" / body "בערוץ ש{{1}} עוקב אחריו פורסם תוכן
  שדורש תשומת לב: {{2}} — אין אינדיקציה שהילד/ה נחשף לתוכן או פתח אותו."
  (final Hebrew copy is a blocking decision; the analyzer's no-interaction
  prompt clause from §2.1 guards the `{{2}}` slot). Created via a new
  `scripts/create_guard_newsletter_alert_template.py` (precedent:
  `create_guard_parent_attention_template.py`); **template approval is an
  external dependency and a launch blocker for notifications**.
- Delivery tracking: unchanged — the `scheduled_actions` row (status,
  provider message id); Ops Center counts via `_NOTIFICATION_KINDS`.
- Send validation: extend the kind set in `services/scheduling.py:320-333`
  and `app/main.py` validator wiring, mirroring the existing kinds.
- **Constraint**: newsletter alerts require the Incident Tracker
  (`GUARD_INCIDENT_TRACKER_ENABLED`); the legacy delivery path is not
  extended. Fail closed (incident persisted, no send, logged) if the
  tracker is off — documented operator requirement, same style as the
  existing tracker cutover notes.

### 5.4 Parent feedback, retention, account deletion

- Feedback v2 buttons on the newsletter template
  (`GUARD_NEWSLETTER_FEEDBACK_ALERT_TEMPLATE_NAME`); extend
  `guard_parent_feedback_handler.py` `_GUARD_KINDS` and the kind→`guard_type`
  mapping (`:306`); migration `0080` widens the `guard_type` CHECKs on
  `guard_parent_feedback`, `guard_parent_feedback_events`,
  `guard_parent_feedback_review_jobs` to include `'newsletter'`.
- Review-context reconstruction
  (`guard_parent_feedback_review_payload.py`): newsletter branch reading
  the assessment's stored window from `guard_newsletter_assessments`,
  verified against `input_content_hash` — same fail-closed rules.
- Retention: identical to Security/Exposure (no automated assessment
  retention; judge evaluations 30 d; feedback per its retention env).
- Account deletion: FK CASCADE covers the new table;
  `alerted_incidents` is already explicitly deleted by
  `remove_user_cleanly.py` — **no script changes required**.

---

## 6. Newsletter Judge and sampling (user §5)

### 6.1 Smallest compatible judge

Extend the existing `GuardJudge` (no new judge class/infrastructure):

- `guard_type` `Literal` widened to `"newsletter"`;
  `NEWSLETTER_JUDGE_PROMPT_VERSION = "guard-newsletter-judge-v1"`;
  `NewsletterJudgeOutput` = existing `_JudgeOutput` shape with
  `expected_correction = {decision: bool|None, evidence_message_ids}` and a
  small failure-category set: `incorrect_decision_false_positive`,
  `incorrect_decision_false_negative`, `evidence_ids_invalid`,
  `evidence_not_supportive`, `reason_inaccurate`, `policy_misapplied`.
  **No child-role category, no `operational_deferral`** — the v5 deferral
  contract exists for Security's identity/media gates; on the newsletter
  path, empty-context/llm-skipped assessments are never enqueued (same
  `_make_judge_job` skip conditions), and media-unavailable is terminal
  (analyzed as text, not deferred), so there is no deferral surface. If a
  deferral case ever emerges it is a contract bug to fix, not a judge
  feature.
- Judge input = the same three-part serialized request (policy / exact
  analyzer input / analyzer output) via the existing serializer; short-ID
  translation reused. Prompt-cache breakpoint: the newsletter judge static
  prefix (judge system prompt + 861-token analyzer policy) will likely
  exceed the 1,024-token minimum — measure with the provider probe and add
  the breakpoint only if eligible (optional; not a blocker).
- Independent evaluation, including deliberately incorrect analyzer
  outputs: `guard_judge_eval_cases.py`-style generator over the newsletter
  Gold (variants: correct gold assessment, decision-flip FP, decision-flip
  FN, invalid evidence ID, evidence-for-false, unsupported reasoning) →
  `echo-guard-newsletter-judge` dataset →
  `tests/evaluation/guard/test_eval_newsletter_judge.py` (marker
  `eval_newsletter_judge`). Pre-registered acceptance: verdict accuracy on
  incorrect-decision variants (target ≥ 0.9 with 3 reps), 100%-style
  agreement on correct variants, no phantom child-role categories.
- Worker integration: `newsletter_judge` + `newsletter_judge_sample_rate`
  ctor params; `_make_judge_job` / `_assessment_output` /
  `_production_policy` / `serialize_production_input` newsletter branches;
  `_evaluate_judge_job` judge selection becomes a 3-way map; annotation-queue
  routing (`POTENTIAL_MISSED` / `DISAGREEMENT` / `RANDOM_AUDIT`) is already
  decision-based and guard-type-agnostic. Config-drift skip, budget
  reservation, lease/claim, LangSmith feedback: unchanged.
- Env (following `GUARD_SECURITY_JUDGE_*` conventions):
  `GUARD_NEWSLETTER_JUDGE_ENABLED=false`, `GUARD_NEWSLETTER_JUDGE_MODEL`,
  `GUARD_NEWSLETTER_JUDGE_REASONING_EFFORT`,
  `GUARD_NEWSLETTER_JUDGE_SAMPLE_RATE=1.0`. Security/Exposure judges are
  untouched.

### 6.2 Sampling strategy — recommendation: uniform, decision-independent

Keep the existing mechanism exactly (SHA-256 threshold at job creation,
before any judgment, uniform over substantive assessments) with a
newsletter-specific rate. **Reject decision-dependent sampling**, because:

1. The implemented PPI population contract
   (`docs/architecture/guard.md` → stratified sampling; `population_projection`
   = latest judgment per assessment, then eligibility) assumes the judged
   population is a uniform sample of assessments. Decision-dependent
   inclusion would make unjudged assessments missing-not-at-random; every
   matrix, exclusion bucket, and projection would silently stop being
   representative, and unbiased estimation would require two-stage
   Horvitz-Thompson weighting plus projection changes across
   `guard_judges_service` / `guard_review_sampling` — new estimator
   complexity before PPI itself exists.
2. The benefit (more judged positives) is already obtained elsewhere:
   every positive produces an alert with parent feedback, and the
   stratified human-review sampling takes any-true strata at 100% within
   the judged population.
3. Under uniform sampling at any rate r, inclusion probability π = r is
   known and constant — the judged population remains a simple random
   sample; the existing matrix/population semantics hold verbatim, and a
   future PPI can reweight to all assessments trivially.

**Cost comparison** (uniform rates; analyzer $0.000137/window and 121
windows/day per 7 children at the 60-min interval are measured [F];
judge $0.0005/job is an estimate anchored on the measured
security-judge-on-newsletter-window cost of $0.000465 [E]; 30.4-day month;
list prices):

| Judge sampling | Monthly @1,000 children | Monthly @7,000 children |
|---|---|---|
| 5% | ≈ $85 total ($13 judge) | ≈ $597 ($92) |
| 10% | ≈ $98 ($26) | ≈ $689 ($184) |
| **20% — recommended steady state** | **≈ $125 ($53)** | **≈ $873 ($368)** |
| 50% | ≈ $203 ($131) | ≈ $1,424 ($919) |
| ~81% (current production effective rate) | ≈ $285 ($213) | ≈ $1,994 ($1,489) |
| 100% (current configured default) | ≈ $335 ($263) | ≈ $2,346 ($1,841) |

("total" = analyzer + judge; incident-matcher cost is negligible —
$0.07/30d across all chats today [F]; link enrichment ≈ $120/$840 per
month is per-message, already paid today, not incremental [F].)

**Recommendation**: launch at 100% (rate `1.0`, matching the other judges'
configured default; at today's 7-children scale this is pennies and gives
the fullest 48 h signal), step down to **20%** once daily volume makes the
judge the dominant term (≈1,000+ children). At 20% and ~17.3 assessments/
child/day, monthly judged volume @1k ≈ 105k — far more than enough to bound
disagreement-rate regressions; the newsletter analyzer's failure modes are
additionally pinned by the Gold suite and by parent feedback on 100% of
alerts.

**PPI auditability (small additive change, recommended)**: add a nullable
`sampling_policy_version` `Text` column to `guard_judge_evaluations`
(migration `0080`), set at enqueue (e.g. `uniform-v1:r=1.0`); NULL on
legacy rows = `uniform-v1:r=1.0` (the configured rate was 1.0 in the
judged era; effective-rate gaps are visible as job statuses). This makes
the first-stage inclusion probability a recorded, per-row fact — required
material for the planned PPI if judge rates ever diverge from 1.0, and it
is the only schema addition this section needs.

---

## 7. Observability (user §6)

All in existing surfaces; no new dashboard, no parallel evaluation infra.

- **Analysis volume + decision distribution**: `OpsCenterService.
  _guard_analysis` (`src/echo_v2/services/ops_center_service.py:1711-1815`)
  gains newsletter queries parallel to the exposure block (`:1763-1815`);
  overview assessment counts (`:2373-2375`) add the third table.
- **Agreement matrix + human validation**: `GuardJudgesService` —
  `_CANDIDATE_FROM`/`_CANDIDATE_COLUMNS` gain a third LEFT JOIN on
  `guard_newsletter_assessments` keyed `j.guard_type='newsletter'` with the
  newsletter decision column (`guard_judges_service.py:66-73`); loops at
  `:375` and `:466` become `("security","exposure","newsletter")`;
  `guard_review_sampling.py` `_retention_days` dict + sweep extended
  (CHECK widened by migration `0080`); the blind review panel and
  `population_projection` work unchanged for the third guard type.
  `guard_operations_routes.py` `guard_type` validators extended.
- **Execution errors**: the newsletter branch emits the existing
  `guard.analysis.failed` / `guard.analysis.completed` pipeline events
  (metadata `chat_type="channel"`; judge events already carry `guard_type`)
  — errors surface in the existing Errors & Incidents tab.
- **Tokens/costs**: `AiUsageRecorder` with `operation="guard_newsletter"`
  (analyzer) and `"guard_newsletter_judge"` (judge); `UsageContext`
  docstring + `docs/operations/ai-costs.md` component list updated;
  `pricing.yaml` needs no new entries (same models). Cache-metrics panels
  render N/A for the uncached newsletter calls — correct, not zero.
- **Incident + notification delivery**: `_NOTIFICATION_KINDS`
  (`ops_center_service.py:72`) gains `guard_newsletter_alert`; outcome-stats
  call sites (`:2019-2020`, `:3014-3015`) extended; incidents visible via
  existing tracker reconciliation stats.
- **Privacy**: newsletter inputs carry no child name (builder receives
  `child_name=""`), no user IDs, no chat JIDs (shared payload contract);
  senders are pseudonymous ("other") because channel messages carry no
  push names [F]. Ops Center unchanged in its privacy posture (metadata
  only, no conversation text in `pipeline_events`).

---

## 8. Production rollout (user §7)

### 8.1 Feature flag

One master flag, default `false`, zero behavior change when off (repo
policy; the `*_ENABLED` boolean precedent `main.py:89-90`):

- **`GUARD_NEWSLETTER_ANALYZER_ENABLED=false`** — no newsletter processor
  or judge constructed, no routing branch taken, ingestion arms 300 s for
  everything, serialization/mappings unchanged: production is
  byte-identical (asserted by flag-off tests).
- **`=true`** — newsletters are scheduled at 3600 s, processed exclusively
  by the Newsletter analyzer, persisted to the new table, judged (if
  `GUARD_NEWSLETTER_JUDGE_ENABLED`) and tracked as `newsletter` incidents.

Subordinate env vars follow existing conventions (none is a routing
switch): `GUARD_NEWSLETTER_QUIET_PERIOD_SECONDS=3600`,
`GUARD_NEWSLETTER_LLM_MODEL` (defaults to the shared guard model like the
others), `GUARD_NEWSLETTER_JUDGE_*` (§6.1),
`GUARD_NEWSLETTER_ALERT_TEMPLATE_NAME`,
`GUARD_NEWSLETTER_FEEDBACK_ALERT_TEMPLATE_NAME`. All documented in
`.env.example` (same PR).

### 8.2 Migration requirements

Single additive migration `0080_guard_newsletter` (upgrade + downgrade;
Postgres integration test under `tests/persistence/`; never run against
production without approval; deployed migrations stay backward-compatible —
all changes are additive/nullable):

1. Create `guard_newsletter_assessments` (+ indexes, FK CASCADEs).
2. Widen CHECKs (drop + re-add constraints, no data change):
   `alerted_incidents.alert_type`, `guard_judge_evaluations.guard_type`,
   `guard_review_samples.guard_type`, `guard_parent_feedback.guard_type`,
   `guard_parent_feedback_events.guard_type`,
   `guard_parent_feedback_review_jobs.guard_type` — each `+ 'newsletter'`.
3. Add nullable `guard_judge_evaluations.sampling_policy_version` (§6.2,
   optional but recommended).

No data backfill. ORM `CheckConstraint`s updated in the same PR.

### 8.3 Rollback

Set `GUARD_NEWSLETTER_ANALYZER_ENABLED=false` (and the judge flag off).
Behavior reverts immediately: routing back to Security at 300 s arming;
already-committed newsletter assessments/incidents remain as inert history
(open incidents auto-close after 24 h); pending newsletter judge jobs are
skipped by the existing config-drift path ("configured judge changed or
disabled"); migration downgrade only if the tables themselves must go
(not required for a behavioral rollback — additive schema is harmless).
The 360dialog template stays approved (unused).

### 8.4 Acceptance criteria (before flag-on)

1. §2.3 EDD re-run passes its pre-registered criteria (incident 10/10;
   extended suite, 0 FP, no regression on existing labels).
2. Judge suite passes §6.1 criteria on deliberately-wrong outputs.
3. Full offline suite green: `.venv/bin/python -m pytest` (incl. new
   persistence tests), coverage gate ≥95%, `ruff check`, `ruff format
   --check`, `mypy` (strict) on changed files.
4. E2E regression tests (below) green.

### 8.5 End-to-end regression tests

- **Routing determinism**: `@newsletter` chat → exactly one newsletter
  assessment, zero Security/Exposure assessments for the same batch; group
  and private chats unchanged; `@broadcast`/`@bot` unchanged; flag off ⇒
  Security assessment with `chat_type='private'` (byte-identical label).
- **Scheduling**: 3600 s arming under flag; 300 s when off;
  earliest-deadline COALESCE; midnight day-cut; `bounded_batch_backlog`
  drain on >40-pending channels; failure backoff.
- **Atomicity/idempotency**: newsletter assessment + judge job + checkpoint
  in one transaction (failure leaves nothing marked); unchanged-retry dedup
  by input hash.
- **Incidents**: NEW → `scheduled_actions` kind `guard_newsletter_alert`
  with interaction-neutral copy asserted (fixed template text + analyzer
  summary contains no read/opened/interacted claim — deterministic check on
  the fixture summary); SAME suppression; ESCALATION version bump;
  recurrence after auto-close.
- **Privacy**: newsletter LLM payload contains no `monitored_child` key,
  no user IDs/JIDs (extend the existing payload-contract tests).
- **Account deletion**: cascade removes newsletter assessments (extend the
  removal-script test).

### 8.6 First 48-hour monitoring plan (read-only)

- Ops Center: newsletter volume + decision distribution (expected: ~120
  windows/day at pilot scale; positives rare — ~1 per 5,700 windows [E]);
  judge agreement matrix (expect verdict=correct ≫ incorrect;
  disagreements triaged same day); token/cost per operation ≈ $0.017/day
  analyzer at pilot scale [E].
- Read-only SQL checks (documented, `BEGIN; SET TRANSACTION READ ONLY`):
  zero new `guard_simple_assessments` rows for `@newsletter` chats; new
  newsletter rows have `chat_type='channel'`, `prompt_version=
  'newsletter-v1'`; max ingestion→`guard_processed_at` lag ≤ ~62 min;
  `scheduled_actions` delivery success for kind `guard_newsletter_alert`;
  incident counts and statuses.
- Error watch: `guard.analysis.failed` on channel chats; judge job
  failures/skips; AI usage recorder error path.
- Go/no-go: any FP alert (parent notified for benign content) triggers
  flag-off + Gold review; sustained lag > 90 min or judge failure spike
  triggers investigation before scale-up.

### 8.7 Estimated monthly costs (repeated from §6.2; user's scales)

| Component | @1,000 children | @7,000 children |
|---|---|---|
| NewsletterAnalyzer (60-min interval) | ≈ $72 | ≈ $505 |
| Judge @ 20% (recommended) | ≈ $53 | ≈ $368 |
| Judge @ 100% (launch) | ≈ $263 | ≈ $1,841 |
| Incident matcher | negligible | negligible |
| **Total @ recommended 20%** | **≈ $125** | **≈ $873** |
| Current Security-on-newsletters (anchor) | ≈ $590 | ≈ $4,100 |

Savings ≈ 79% at 20% sampling (≈ 43-48% even at 100% judge), plus −54% of
Security windows and −31% of judge jobs of queue/worker load [F/E]. All
list-price estimates, not invoices; the incentivized tier makes current
pilot invoices ≈ $0 (`docs/operations/ai-costs.md`).

### 8.8 Consent / privacy-policy review

The monitoring promise changes for channels: from Security-style
conversation monitoring to dedicated content screening — and the child's
name is no longer sent to the provider for those chats (improvement).
Required: owner/legal review of `src/echo_v2/app/static/privacy.html` and
the authorization copy; if wording changes, follow the versioning
procedure (archive → bump `PRIVACY_POLICY_VERSION`/`SHA256` in
`services/guard_consent.py` → drift test). **Blocking decision** — no code
beyond the procedure; existing consents remain valid (consent is per
guardian-child enrollment, not per analyzer [F]).

---

## 9. Components: reused / modified / introduced

**Reused unchanged (by construction):** `list_due` scheduling and the
`guard_chat_state` machine; `SimpleGuardConversationBuilder` (window,
caps, day-cut, straggler re-anchor, enrichment overlay);
`resolve_sender_labels`; per-chat advisory lock; checkpoint/backlog/failure
backoff; `guard_judge_evaluations` outbox (claim/lease/budget/retention);
`GuardJudge` evaluation flow; `IncidentTracker` decision machinery and
`IncidentMatcher`; `scheduled_actions` delivery + feedback buttons;
`AiUsageRecorder`/`PricingService`; Ops Center surfaces; sync/Gold review
flows; WFM and legacy paths; `@broadcast`/`@bot` handling.

**Modified (branch/parameter additions, no existing behavior change when
flag off):** `chat_ingestion.py` (quiet-period conditional);
`guard_conversation.py` (optional channel chat-type mapping);
`guard_conversation_payload.py::serialize_production_input` (Literal);
`guard_simple_worker.py` (routing branch, newsletter judge params,
3-way judge selection, `_assessment_output`/`_production_policy`);
`incident_tracker.py` (+`evaluate_newsletter`, payload branch);
`incident_matcher.py` (+`from_newsletter`);
`guard_parent_feedback_handler.py` (kind/guard_type mapping);
`scheduling.py` (kind set); `guard_judges_service.py` (third join + loops);
`guard_review_sampling.py` (retention dict); `ops_center_service.py`
(queries, kinds); `guard_operations_routes.py` (validators); `main.py`
(wiring); `orm.py` (new row + CHECKs); `.env.example`; docs (same PR:
`docs/architecture/guard.md`, `docs/operations/ai-costs.md`,
`docs/operations/ops-center.md`, `tests/evaluation/guard/README.md`,
`docs/cli-reference.md` if any script interface is added).

**Introduced:** `services/guard_newsletter_analyzer.py`;
`domain/guard_newsletter.py`; `services/guard_newsletter_processor.py`;
`persistence/postgres_guard_newsletter.py`; migration `0080`;
`scripts/create_guard_newsletter_alert_template.py`; judge prompt/output
block in `guard_judge.py`; newsletter eval suites + judge-case generator;
canonical schema extension; the new 360dialog template (external).

**Impact on PPI:** the stratified data-collection frame extends to a third
analyzer (frame rows, blind labels, `population_projection`); uniform
decision-independent judge sampling keeps the population contract intact;
`judge_prompt_version` per row (existing) + recommended
`sampling_policy_version` make both sampling stages auditable for the
planned estimator. No estimator is introduced here.

---

## 10. Complexity, sequence, and slicing

Complexity (size/risk, not time): **Phase 0 S · Phase 1 S-M · Phase 2 M ·
Phase 3 M-L · Phase 4 M · Phase 5 M · Phase 6 S-M · Phase 7 M · Phase 8 S**.
Overall: a medium integration — the risk concentrates in Phase 3 (routing
invariants) and Phase 4 (parent-facing copy), both covered by the E2E
tests above.

1. **Phase 0 — EDD (no production code):** commit the untracked PoC
   artifacts; broaden taxonomy; extend Gold (preserve labels); re-run
   incident replay + suite; write the EDD addendum.
2. **Phase 1 — analyzer:** promote to `services/guard_newsletter_analyzer.py`
   (+`summary`, recorder, versions) + unit tests.
3. **Phase 2 — persistence:** migration `0080` + ORM + repo +
   `commit_newsletter_outcome` + persistence tests.
4. **Phase 3 — routing/scheduling:** processor, builder flag, payload
   serializer branch, worker branch + judge-job plumbing (judge comes
   Phase 5 — the branch works with judge disabled), ingestion quiet
   period, `main.py` wiring, flag-off identity tests, E2E routing tests.
5. **Phase 4 — incidents/notifications/feedback:** tracker + matcher +
   template script + handler/kind extensions + review-context branch +
   tests; create and approve the 360dialog template.
6. **Phase 5 — judge:** `GuardJudge` extension, worker dispatch, env
   wiring, judge-case generator, judge eval suite, `sampling_policy_version`.
7. **Phase 6 — observability:** ops/judges/review-sampling extensions,
   ledger docstrings, docs.
8. **Phase 7 — canonical Gold:** schema extension, case migration, sync
   dataset, README; isolation-contract tests.
9. **Phase 8 — rollout:** `.env.example`, rollout checklist, 48 h
   monitoring (read-only), owner sign-off, flag-on.

Suggested PR slicing (each shippable with the flag off, targeting `main`):
PR-A = Phases 0-2; PR-B = Phases 3-4; PR-C = Phases 5-6; PR-D = Phase 7 +
docs + rollout plan. Alternatively one cohesive PR if review capacity
allows — the repo favors one cohesive minimal integration.

---

## 11. Blocking decisions requiring owner approval

1. **Privacy-policy/consent wording** (§8.8) — product/legal; gates
   flag-on.
2. **360dialog template copy (Hebrew) + approval** (§5.3) — external
   dependency; gates notifications (and therefore flag-on).
3. **Judge sampling policy** — approve uniform 100%-at-launch → 20%-at-
   scale, or pick another column of §6.2 (all quantified); approve the
   `sampling_policy_version` column.
4. **Contract `summary` field** — approve adding it (recommended, required
   by incident/notification infrastructure) vs reusing `reason`.
5. **Canonical Gold integration** (§2.4) — approve extending
   `canonical_v1.json` with channel cases + a new LangSmith dataset, vs
   keeping the standalone newsletter Gold (not recommended: parallel
   infrastructure).
6. **24 h incident auto-close for channels** — confirm the SAME/recurrence
   semantics are acceptable, or set a channel-specific window.
7. **Historical incident in Gold** — decide NOT to include (recommended;
   real channel content, restricted origin) or authorize a
   `real_pseudonymized` local-only case.

## 12. Launch blockers vs optional improvements

**Launch blockers (must ship before flag-on):** Phase 0 taxonomy fix +
suite re-run; routing/scheduling/persistence with flag-off identity;
incident tracker extension + approved interaction-neutral template;
acceptance criteria §8.4; E2E tests §8.5; privacy-policy decision; Ops
Center volume/decision/matrix visibility (minimum: the §7 queries) and the
48 h monitoring plan.

**Explicitly optional / deferred (separate follow-ups):** cheaper-model
EDD for the analyzer; judge prompt-prefix caching (probe first);
`sampling_policy_version` if deferred (revisit before any rate < 1.0 goes
live); PPI estimator (already planned repo-wide); canonical-Gold migration
of the newsletter suite (Phase 7 can trail flag-on — the EDD runner remains
the interim gate); per-analyzer judge throughput (shared queue is
sufficient — newsletter adds ≤ ~1/3 of today's Security job volume);
`@broadcast`/status policy (out of scope, different semantics); WAHA
group-name gap (unrelated).
