# Echo Guard Evaluation

Guard evaluation is organized around a single canonical conversation
Gold set and LangSmith datasets. Every evaluation runs the actual
production components — no evaluation-specific prompts or simplified
analyzer behavior.

## Representative review candidates (approval-gated, like every source)

Representative review labels become canonical-schema candidates through
the SAME approval-gated lifecycle as investigation validations — there
is no unapproved export path. Every valid representative label
immediately derives its regression candidate (visible in the Guard
Overview "What did we learn from feedback?" section with
`representative` source attribution); after approval,
`scripts/export_guard_feedback_candidates.py --candidates` exports it
with the shared validation, fingerprint deduplication, conflict
reporting and manual-merge admission (sourced entirely from PostgreSQL;
representative approvals are re-verified against the identity's current
EFFECTIVE labels — the cross-source merge, since representative labels
and their auxiliary payloads survive evaluation retention).
`insufficient_information` labels never become Gold expectations; the
OPTIONAL auxiliary labels (Security `category` + `child_role`,
Exposure/Newsletter `category`, captured blind) enrich the candidate —
a missing auxiliary label is never a contradiction with an
investigation's labeled value; two different explicitly-assigned values
are a conflict. Exposure candidates must be group chats and Newsletter
candidates channel chats. See `docs/architecture/guard.md` → Guard
feedback loops.

## Architecture

```text
tests/evaluation/guard/gold/canonical_v1.json   canonical Gold (local source of truth)
tests/evaluation/guard/gold/candidates_v1.json   unreviewed legacy candidates (never scored)
tests/evaluation/guard/gold/migration_map_v1.json old → new case mapping
src/echo_v2/evals/                              schema, example builders, sync, evaluators, metadata
tests/evaluation/guard/eval_support.py           runner glue (targets, options, matcher examples)
scripts/sync_guard_datasets.py                   LangSmith dataset migration/sync (dry-run default)
```

Label semantics in the canonical Gold — four states, strictly:

- `true` / `false` — reviewed decision.
- `null` — an **operational-null expectation** (the analyzer correctly
  produces no valid assessment, e.g. missing media defers the conclusion);
  validated, never skipped. Semantic-null (model-uncertainty) expectations
  were removed with the binary analyzer contract — the model returns
  only `true`/`false`, and a model-returned `null` is a validation failure.
- *absent expectation* — not labeled / not applicable; never scored.

Every labeled checkpoint carries **exactly one accepted decision** — the
binary contract forbids multi-accepted labels; the only non-boolean
expectations are explicitly approved operational nulls (currently
`critical_media_missing@media-1`, Exposure), pinned by the offline
contract tests.

Each canonical case carries: stable `case_id`, family, chat type,
split (`dev`/`holdout`/`candidate`), origin (privacy class:
`synthetic` / `reconstructed` / `real_pseudonymized`), source
provenance, stable message IDs, chronological checkpoints, and
optional Security and/or Exposure expectations per checkpoint. A case
that is unlabeled for one analyzer is simply never scored for it.
Cases whose analyzer input depends on the chat namespace carry an
optional `chat_id` (absent on every historical case — the payload
builder then uses the `case_id`, so content hashes are unchanged):
`bot_ai` cases (`bot_ai_benign`, `bot_ai_distress`) carry an `@bot`
id, so the production payload serializes the structural
`chat_counterpart: "ai_assistant"` marker (private 1:1 AI-assistant
conversations — the benign case must stay negative, the distress case
must alert; the deterministic offline contract is
`test_bot_chat_analyzer_contract.py`).

Newsletter cases (`family: newsletter_content`, `chat_type: "channel"`)
carry `newsletter` checkpoint expectations (a single accepted binary
decision plus optional required evidence — no child-role labels; a channel
is one-way and no case may contain child-authored messages or a child
name). The production Newsletter analyzer runs against them via
`test_eval_newsletter_analyzer.py` (`eval_newsletter` marker); the
newsletter judge cases (binary decision flips only — operational nulls are
backend artifacts and are never judged) run via
`test_eval_newsletter_judge.py` (`eval_newsletter_judge` marker).

### Supplementary harm categories (Security/Newsletter)

Security and Newsletter positive checkpoints additionally carry an
optional `accepted_categories` list — the reviewed set of acceptable
primary harm categories for a **correctly detected positive** decision
(Security: `bullying`, `violence`, `coercion`, `sexual_harm`,
`unsafe_contact`, `emotional_distress`, `boundary_violation`, `other`;
Newsletter: `sexual_content`, `self_harm`, `dangerous_challenge`,
`extreme_violence`, `drug_solicitation`, `gambling`, `scam`, `other`;
multiple acceptable categories are allowed where genuinely overlapping).
The category is supplementary telemetry on the analyzer output contract
(`baseline-b-v9-categories` / `newsletter-v2-categories`): exactly one
category on a true decision, null otherwise, and the binary decision is
independent of the classification. Evaluation keeps it strictly separate
from the binary gate: `category_correct` is a per-example score, the
summary reports conditional category accuracy among decision-correct
positives with labels (missed positives stay false negatives and are
excluded from the conditional denominator — a pre-category baseline has
no category accuracy, which is unavailable rather than zero), label
coverage, and category-contract violations; a wrong category never fails
the binary full contract. Labels are established independently from the
reviewed conversations and frozen before candidate evaluation — never
derived from model outputs.

### Natural-names input adaptation

The canonical Gold stores the monitored child as the `child` sender
label; production analyzers receive participant display names with
`is_monitored_child` on the child's messages. The adapter
(`evals/canonical.py::adapt_gold_sender_labels`, used by
`conversation_from_payload` and the judge-case generators) maps Gold
`child` senders to the case's configured child name plus the flag at
evaluation time; `other_N` role labels pass through as the production
fallback vocabulary. The Gold file and the LangSmith analyzer datasets
are unchanged by this adaptation — only the runtime input
representation differs. Generated judge cases embed the adapted
(new-format) serialized inputs, so the judge datasets change shape on
the next approved `scripts/sync_guard_datasets.py --apply` (counts
must be re-verified against the regenerated local projection).

### Known identity-attribution limitations of the production baseline

The `identity_ambiguity` family (2026-12-13) records the measured
limitations of the production Security Analyzer prompt
(`baseline-b-v8-natural-names`) under the owner-approved
competing-referent identity policy: competing-referent false positives
(same-named participant / external / unresolved referents), an
elimination-corroboration false negative for absent monitored
children, and a stochastic same-name production false positive
(0/39 local replays; proven in production 2026-12-12). Three prompt
revisions were evaluated and rejected — behavior on the identical
input swung from 0/30 to 20/25 false positives across formulations.
Full results, the rejected prompt texts, and the statistical treatment
are preserved in `IDENTITY_EVALUATION_2026-12-13.md`; re-use them for
future model or prompt comparisons rather than re-deriving.

## Datasets (LangSmith)

| Dataset | Contents | Examples | Link |
|---|---|---|---|
| `echo-guard-security` | one example per Security-labeled checkpoint | 75 | [dataset](https://smith.langchain.com/o/dd83c8de-79fa-5f7e-b2e4-09a25cc5d946/datasets/fb698d7a-1164-4119-a6b5-f932818f6ea2) |
| `echo-guard-exposure` | one example per Exposure-labeled checkpoint | 28 | [dataset](https://smith.langchain.com/o/dd83c8de-79fa-5f7e-b2e4-09a25cc5d946/datasets/99852d76-ea46-4a01-bdce-874f5e94c8e2) |
| `echo-guard-newsletter` | one example per Newsletter-labeled channel checkpoint | 25 | (created on the next approved sync) |
| `echo-guard-security-judge` | generated judge cases (all variants) | 324 | [dataset](https://smith.langchain.com/o/dd83c8de-79fa-5f7e-b2e4-09a25cc5d946/datasets/b4ea17d5-08ff-45e4-9545-e559cfcc20a7) |
| `echo-guard-exposure-judge` | generated judge cases (all variants) | 120 | [dataset](https://smith.langchain.com/o/dd83c8de-79fa-5f7e-b2e4-09a25cc5d946/datasets/275c9da9-7c6b-4966-b7bc-77b40c59619a) |
| `echo-guard-newsletter-judge` | generated judge cases (binary variants) | 125 | (created on the next approved sync) |
| `echo-guard-incident-matcher` | self-contained assessment+history examples | 17 | [dataset](https://smith.langchain.com/o/dd83c8de-79fa-5f7e-b2e4-09a25cc5d946/datasets/b2ee7f81-b784-4d29-9585-8c7e9404774d) |

Example counts are the non-restricted (uploadable) projection of the
local canonical Gold: 92 Security-labeled and 39 Exposure-labeled
checkpoints, of which 8 Security and 2 Exposure are restricted-origin
(`real_pseudonymized`) and run only locally with
`GUARD_EVAL_INCLUDE_REAL=1` (uploads are then disabled by the runner).
The uploadable projection grew by nine cases (84 Security / 37 Exposure
remote examples after the next approved sync) with the 2026-12-12/13
`identity_ambiguity` EDD family; the restricted addition
(`real_same_name_other_target`, the same-name identity-misattribution
production false positive) is local-only and never reaches the remote
datasets. The counts above reflect the local Gold as of the
2026-12-13 competing-referent policy update — always verify counts
against `canonical_v1.json` when the local file changes.

**Re-synchronized after the binary-contract relabels** (2026-12-10,
after #181/#183): the remote datasets still carried the pre-binary
2026-12-04 state (556 examples). The approved reconciliation applied
the sync (37 creates, 427 updates: binary analyzer policy/prompt
versions plus re-labeled Gold expectations) and soft-deleted 29
obsolete generated judge variants — proven machine-generated by
reproducing the remote state byte-identically from the pre-#181 tree
(zero `human_reviewed`, no remote edits since 2026-12-04). Every
remote example now matches the local projection exactly (keys,
stable IDs, inputs, expected outputs, content hashes; 564 examples),
a second dry-run reported everything `unchanged`, and the
pre-reconciliation state remains retrievable via dataset versions
(`--as-of`) and `frozen_echo_guard_*_v2.json`; the reconciled state
is frozen in `frozen_echo_guard_*_v3.json`.

**The migration has been applied and verified** (2026-12-03): every
dataset was read back and checked for example counts, stable IDs,
inputs, expected outputs, metadata, sync idempotency (second run: all
`unchanged`), and privacy (no `real_pseudonymized` origin). Frozen
backups of all five datasets are in
`tests/evaluation/results/frozen_echo_guard_*_v1.json`. LangSmith is
now the authoritative source for editable Gold examples; the local
fixtures remain the fallback and migration source. The matcher dataset
excludes the eight real production assessments from the
`mikush_pain_breathing` case (they contain a real child's name) —
they can be added only with explicit privacy authorization.

### Dataset import (dry run by default)

```bash
.venv/bin/python scripts/sync_guard_datasets.py --list        # inspect the workspace
.venv/bin/python scripts/sync_guard_datasets.py                # plan all datasets (dry run)
.venv/bin/python scripts/sync_guard_datasets.py security      # plan one dataset
```

Applying requires an explicit flag and writes stable-ID examples
(idempotent — rerunning reports everything `unchanged`):

```bash
.venv/bin/python scripts/sync_guard_datasets.py --apply        # requires approval
```

Sync guarantees: content-hash change detection, no remote deletions,
never overwrites examples flagged `human_reviewed` in metadata
(reports them as conflicts), preserves reviewer-added metadata keys
on update. Privacy-restricted conversations (`real_pseudonymized`
origin — the `ambiguity_*` and `real_cherries_*` cases) are **skipped
unless `--allow-real-conversations` is passed** and their retention /
external processing has been explicitly authorized.

### Frozen dataset export

```bash
.venv/bin/python scripts/sync_guard_datasets.py security \
    --export-frozen tests/evaluation/results/frozen_security.json
.venv/bin/python scripts/sync_guard_datasets.py security \
    --export-frozen out.json --as-of "<version tag or ISO datetime>"
```

## Running evaluations

All real-provider evaluations are excluded from ordinary pytest and
CI (markers `eval_*` are deselected in `pyproject.toml`). Load
credentials first:

```bash
set -a && . ./.env && set +a
```

Independent suites:

```bash
.venv/bin/python -m pytest tests/evaluation/guard/test_eval_security_analyzer.py -m eval_security -v -s
.venv/bin/python -m pytest tests/evaluation/guard/test_eval_exposure_analyzer.py -m eval_exposure -v -s
.venv/bin/python -m pytest tests/evaluation/guard/test_eval_newsletter_analyzer.py -m eval_newsletter -v -s
.venv/bin/python -m pytest tests/evaluation/guard/test_eval_security_judge.py -m eval_security_judge -v -s
.venv/bin/python -m pytest tests/evaluation/guard/test_eval_exposure_judge.py -m eval_exposure_judge -v -s
.venv/bin/python -m pytest tests/evaluation/guard/test_eval_newsletter_judge.py -m eval_newsletter_judge -v -s
.venv/bin/python -m pytest tests/evaluation/guard/test_eval_incident_matcher.py -m eval_incident_matcher -v -s
.venv/bin/python -m pytest -m eval_guard -v -s          # everything
```

Isolation is structural and contract-tested: the Security evaluation
never constructs or invokes the Exposure analyzer, judges, or the
Incident Matcher — and symmetrically for every other suite
(`test_eval_runner_isolation_contract.py`).

### Dataset source and filters

Runners read local canonical Gold by default. To run locally without creating
or uploading a LangSmith experiment, set `GUARD_EVAL_UPLOAD_RESULTS=0` and
`LANGSMITH_TRACING=false`; the runner still calls the real model and computes
all local evaluators, but prints only the local experiment name. Example:

```bash
GUARD_EVAL_SOURCE=local GUARD_EVAL_UPLOAD_RESULTS=0 \
GUARD_EVAL_CASE_IDS=simple_meetup_benign GUARD_EVAL_REPETITIONS=1 \
GUARD_EVAL_REPORT_ONLY=1 LANGSMITH_TRACING=false \
  .venv/bin/python -m pytest tests/evaluation/guard/test_eval_security_analyzer.py -m eval_security -v -s
```

The privacy guard remains stronger than this override: local runs with
`GUARD_EVAL_INCLUDE_REAL=1` never upload, even if uploads are explicitly
requested.

For a controlled payload-order comparison, pin one remote dataset version
and run each analyzer with `GUARD_EVAL_INPUT_ORDER=legacy` and
`GUARD_EVAL_INPUT_ORDER=optimized`. Keep `LANGSMITH_TRACING=false` to disable
application traces; set `GUARD_EVAL_UPLOAD_RESULTS=1` when you want the
LangSmith evaluation experiments/feedback stored. Each analyzer's summary
prints precision, recall, TP, FP, FN, and TN.

```bash
set -a && . ./.env && set +a
VERSION=2026-12-08T17:52:58+00:00
for ORDER in legacy optimized; do
  GUARD_EVAL_SOURCE=langsmith GUARD_EVAL_DATASET_VERSION="$VERSION" \
  GUARD_EVAL_INPUT_ORDER="$ORDER" GUARD_EVAL_REPETITIONS=3 \
  GUARD_EVAL_REPORT_ONLY=1 GUARD_EVAL_UPLOAD_RESULTS=1 \
  GUARD_SIMPLE_LLM_MODEL=gpt-6-luna LANGSMITH_TRACING=false \
    .venv/bin/python -m pytest tests/evaluation/guard/test_eval_security_analyzer.py -m eval_security -v -s
  GUARD_EVAL_SOURCE=langsmith GUARD_EVAL_DATASET_VERSION="$VERSION" \
  GUARD_EVAL_INPUT_ORDER="$ORDER" GUARD_EVAL_REPETITIONS=3 \
  GUARD_EVAL_REPORT_ONLY=1 GUARD_EVAL_UPLOAD_RESULTS=1 \
  GUARD_EXPOSURE_LLM_MODEL=gpt-6-luna LANGSMITH_TRACING=false \
    .venv/bin/python -m pytest tests/evaluation/guard/test_eval_exposure_analyzer.py -m eval_exposure -v -s
done
```

Judge payload-order comparisons use the pinned `echo-guard-security-judge` and
`echo-guard-exposure-judge` datasets with the same `GUARD_EVAL_INPUT_ORDER` flag
and `GUARD_EVAL_REPETITIONS=3`; run `test_eval_security_judge.py -m
eval_security_judge` and `test_eval_exposure_judge.py -m eval_exposure_judge` for
the two isolated judge suites. Set `GUARD_JUDGE_EVAL_MODEL` and
`GUARD_JUDGE_EVAL_REASONING_EFFORT` to the same values for both orders.

After the LangSmith migration is approved, set `GUARD_EVAL_SOURCE=langsmith` to evaluate
the remote datasets (with `GUARD_EVAL_DATASET_VERSION` pinning a
frozen dataset version, and `GUARD_EVAL_SPLIT` selecting a split).

| Env var | Meaning |
|---|---|
| `GUARD_EVAL_CASE_IDS` | comma-separated case IDs |
| `GUARD_EVAL_FAMILY` | scenario family filter |
| `GUARD_EVAL_SPLIT` | dataset split (`dev`, `holdout`) |
| `GUARD_EVAL_CASE_LIMIT` | smoke-test case limit |
| `GUARD_EVAL_REPETITIONS` | repeated runs for stability (default 1) |
| `GUARD_EVAL_CONCURRENCY` | concurrent requests (default 2) |
| `GUARD_EVAL_REPORT_ONLY` | `1` = never fail on mismatches |
| `GUARD_EVAL_MIN_PASS_RATE` | full-contract threshold (default 1.0) |
| `GUARD_EVAL_INCLUDE_REAL` | `1` = include privacy-restricted cases |
| `GUARD_EVAL_SOURCE` | `local` (default) or `langsmith` |
| `GUARD_EVAL_UPLOAD_RESULTS` | `0` = no evaluation experiment upload; `1` = upload evaluation runs/feedback; restricted local inputs always remain offline |
| `GUARD_EVAL_INPUT_ORDER` | `optimized` (default) or `legacy` (pre-change user-payload ordering; comparison only) |
| `GUARD_EVAL_REQUEST_TIMEOUT_SECONDS` | bounded provider request timeout; default 60, allowed 1–300 |
| `GUARD_EVAL_DATASET_VERSION` | frozen dataset tag / ISO datetime |
| `GUARD_EVAL_RESULTS_JSON` | local path for the per-example results dump used by offline rescoring (privacy-minimal: identity metadata, Gold expectations, decision-level outputs and feedback scores — never conversation inputs or free-text summary/reason/explanation fields; keep it under the git-ignored `tests/evaluation/results/`) |

The results dump enables offline rescoring
(`scripts/rescore_guard_recorded_runs.py`): recorded outputs are scored
against any Gold file without new LLM calls, with abstention-aware
metrics — conditional precision/recall (definitive predictions only)
next to the effective positive detection rate (abstentions count as
non-detections), decision coverage, and legacy-null counts by Gold
class. `--cell-e-gold` restricts scoring to checkpoints whose
expectation is identical in both Gold files (the unchanged
strict-label comparison population); `--compare-results` produces
per-checkpoint decision transitions between two dump sets.

Run the production-path cache benchmark (synthetic conversation bodies,
production serializers and model settings; no LangSmith traces or
uploads):

```bash
set -a && . ./.env && set +a
GUARD_SIMPLE_LLM_MODEL=gpt-6-luna GUARD_EXPOSURE_LLM_MODEL=gpt-6-luna \
GUARD_JUDGE_PROVIDER=openai GUARD_JUDGE_EVAL_MODEL=gpt-6-luna \
GUARD_JUDGE_EVAL_REASONING_EFFORT=medium LANGSMITH_TRACING=false \
  .venv/bin/python scripts/benchmark_guard_cache_structures.py --mode growth
```

The benchmark reports provider cache reads/writes by incremental steps,
cold probes versus follow-ups, list-price savings estimates, median/P95
latency, and structural prefix/isolation checks. Variant `P` runs the
exact production request path with prompt caching on; `A` with caching
off. Cache reads are provider-reported prefix tokens; exact GPT-6 Luna
tokenizer counts are not available offline. (The earlier
`benchmark_guard_prompt_cache.py` legacy-vs-optimized benchmark was
removed 2026-12-13; its findings are recorded in `BASELINE.md`.)

Models keep the production variables: `GUARD_SIMPLE_LLM_MODEL`,
`GUARD_EXPOSURE_LLM_MODEL`, `GUARD_LLM_MODEL_NAME`, `LLM_MODEL_NAME`;
judges use `GUARD_JUDGE_*` (provider, per-guard model, reasoning
effort, retries, timeout); the matcher uses `INCIDENT_MATCHER_LLM_MODEL`.

### One case / one family / repetitions

```bash
GUARD_EVAL_CASE_IDS=simple_repeated_group_targeting \
  .venv/bin/python -m pytest tests/evaluation/guard/test_eval_security_analyzer.py -m eval_security -v -s
GUARD_EVAL_FAMILY=peer_safety \
  .venv/bin/python -m pytest tests/evaluation/guard/test_eval_security_analyzer.py -m eval_security -v -s
GUARD_EVAL_REPETITIONS=3 \
  .venv/bin/python -m pytest tests/evaluation/guard/test_eval_exposure_analyzer.py -m eval_exposure -v -s
GUARD_EVAL_CASE_LIMIT=5 GUARD_EVAL_REPORT_ONLY=1 \
  .venv/bin/python -m pytest tests/evaluation/guard/test_eval_incident_matcher.py -m eval_incident_matcher -v -s
```

## Metrics

Deterministic Python evaluators compare actual outputs against Gold —
an LLM never judges a boolean expectation. Per-example feedback keys:
`decision_correct`, `role_correct` / `category_correct` (only where
labeled), `evidence_within_prefix`, `required_evidence_covered`,
`full_contract`. The summary evaluator reports:

- totals, labeled vs. unlabeled checkpoints
- decision accuracy and full-contract pass rate (execution failures
  count as failures and are also reported separately)
- precision / recall over **strict** expectations only (ambiguous
  multi-accepted checkpoints are excluded from binary denominators)
- false positives / false negatives / true positives / true negatives
- uncertain predictions and uncertainty errors (expected-`null`
  answered concretely, or a confident label answered `null`) —
  **`uncertainty_errors` is a diagnostic metric, not a count of
  incorrect decisions**: it includes abstentions that are
  Gold-accepted on multi-accepted expectations. Report it alongside
  decision accuracy, never as a failure count on its own.
- uncertainty accuracy over expected-`null` checkpoints
- role accuracy where labeled, category accuracy where labeled
  (Exposure single expected category), conditional category accuracy
  among decision-correct positives carrying Security/Newsletter
  `accepted_categories` labels, category-label coverage, and
  category-contract violations
- evidence failures (references outside the checkpoint prefix;
  required evidence not covered)

For abstention-aware comparisons (binary-contract evaluations), use
the offline rescoring utility
(`scripts/rescore_guard_recorded_runs.py`), which additionally reports
conditional precision/recall among definitive predictions, the
effective positive detection rate (abstentions count as
non-detections), decision coverage, legacy-null counts by Gold class,
per-repetition mean/std/min–max, and per-checkpoint decision stability
— always distinguishing repeated observations from distinct
checkpoints.

## Experiments and comparisons

Every run is a LangSmith experiment recording: component, model,
provider, reasoning effort, analyzer/prompt versions, prompt hash,
dataset name/version/split/source, git commit and dirty flag,
evaluation contract version, repetition count, and timestamp.
Per-example latency and token usage are captured where the provider
reports them (never invented).

Before/after a prompt change (the core workflow) — both runs evaluate
the **same frozen remote dataset version**, and experiment metadata
never claims a dataset version for local runs:

```bash
# Run 1: baseline against the frozen remote version
GUARD_EVAL_SOURCE=langsmith GUARD_EVAL_DATASET_VERSION=latest \
  .venv/bin/python -m pytest tests/evaluation/guard/test_eval_security_analyzer.py -m eval_security -v -s

# ...edit the production prompt locally...

# Run 2: the SAME frozen version — the only variable is the prompt
GUARD_EVAL_SOURCE=langsmith GUARD_EVAL_DATASET_VERSION=latest \
  .venv/bin/python -m pytest tests/evaluation/guard/test_eval_security_analyzer.py -m eval_security -v -s
```

Compare the two experiments in the LangSmith compare view (the
runner prints the experiment URL); the per-example rows show exactly
which checkpoints improved and which regressed. Baseline promotion
is an explicit human decision — nothing advances automatically.

### Expected API call counts

Standalone suites (per repetition, defaults, non-restricted local Gold):

| Suite | LLM calls |
|---|---|
| Security analyzer | 75 |
| Exposure analyzer | 28 |
| Newsletter analyzer | 25 |
| Security judge | 324 |
| Exposure judge | 120 |
| Newsletter judge | 125 |
| Incident matcher | 17 |
| **Total (all standalone)** | **714** |

The umbrella `-m eval_guard` selection additionally runs the Incident
Tracker integration evaluations (`test_incident_tracker_eval.py`,
`test_incident_tracker_e2e.py`), which replay full conversations
through the analyzer + matcher + tracker — expect several hundred
additional LLM calls beyond the 564 above. Use the standalone suites
for cheap, isolated runs.

### Editing Gold examples directly in LangSmith

After the migration, LangSmith is authoritative for editable Gold:

1. Open a dataset (links above) and edit an example's **outputs**
   (the reference expectations) or **inputs** (the conversation) in
   the LangSmith UI.
2. The next `GUARD_EVAL_SOURCE=langsmith` evaluation immediately uses
   the edited expectation — no repository change required.
3. To mark an example as human-reviewed (protected from local
   overwrites), set `"human_reviewed": true` in its metadata. The
   sync tool then reports a **conflict** instead of updating it when
   local fixtures disagree — resolve deliberately, never silently.
4. To fold a LangSmith edit back into the repository (recommended for
   review history), apply the same edit to
   `tests/evaluation/guard/gold/canonical_v1.json` so the local
   fallback and the frozen backups stay consistent.
5. Never delete examples remotely — the sync never deletes; prune by
   removing them from the local fixtures after an explicit decision.

## Judges

Judge examples are generated from the canonical Gold (variants:
correct gold assessment, alternative valid reasoning, unsupported
reasoning, invalid evidence, wrong child role, incorrect decision,
incorrect uncertainty). The judge receives the original analyzer
input, the analyzer output under evaluation, and the production
analyzer policy — never Gold labels or corruption metadata; those
are used only by the deterministic comparator
(`test_guard_judge_eval_contract.py` enforces this). Examples carry
the Gold `family` (real scenario family) and `gold_decisions`
reference outputs for per-family correction metrics.

Known coverage gaps (not invented around): Security Gold has no
expected evidence IDs, so correct-positive assessments are omitted;
Exposure Gold has no expected categories, so wrong-category variants
do not exist.

Correction-contract metrics (since the judge v5 EDD): the summary
reports `null_correction_count` / `null_correction_rate` (incorrect
verdicts proposing a null decision — total, deferral-backed included),
`semantic_null_correction_count` (null without an operational
deferral), `null_correction_deferral_count` (null + explicit
`operational_deferral`), `binary_correction_coverage` (fraction of
incorrect verdicts carrying a binary corrected decision),
`binary_decision_accuracy` (proposed correction decision vs the
single-boolean Gold decision on incorrect-verdict cases), and
`family_correction_breakdown` (per family, including the
`identity_ambiguity` acceptance family).
Remote judge datasets synced before these fields lack `family` /
`gold_decisions` on examples; per-family metrics then fall back to
the aggregate until the next approved `sync_guard_datasets.py --apply`
regenerates them.

## Incident Matcher

Matcher examples keep assessment-history inputs (candidates
accumulated by the deterministic gold replay) rather than raw
conversations, so each example is independently evaluable while
preserving sequential semantics. Coverage: NEW / SAME / ESCALATION,
distinct simultaneous incidents, repeated assessments, closed
incident recurrence, and security/exposure independence. The
Incident Tracker integration tests (`test_incident_tracker_eval.py`,
`test_incident_tracker_e2e.py`) are preserved unchanged.

## Production feedback → Gold

Quality loop (implemented): production assessment → parent feedback
(`guard_parent_feedback`, via the LangSmith annotation queue), stratified
representative review (`guard_review_samples`), or investigation human
validation (`guard_judge_review_events`, `event_type='human_review'`) →
human review → approved canonical Gold candidate → regression
evaluation. All signals are *never* automatic Gold labels; human review
decides expected behavior, and only approved examples enter scored
datasets (merged into the canonical fixtures — or, post-migration, the
LangSmith dataset — with provenance retained).

Feedback-sourced candidates (`--candidates` export mode, BOTH sources):
every human validation from the judge-evaluation investigation panels
and every valid representative review label is turned — synchronously,
deterministically, without LLM calls — into a canonical-schema
candidate identified by (conversation fingerprint, guard type), with
source attribution (`investigation` / `representative`; identities
supported by both sources collapse to one row). Ground truths of one
identity are MERGED: decisions must agree and each auxiliary field
takes its explicitly assigned value with per-field provenance — a
missing auxiliary label is never a contradiction, while two different
explicitly-assigned values are a conflict that fails closed.
Investigation ground truth resolves from the latest review event
(explicit event ground truth wins; otherwise `analyzer_correct`
endorses the analyzer output, `judge_correct` endorses the judge's
`expected_correction`; operational nulls never become semantic
labels); representative annotations establish binary ground truth
with optional blind-captured auxiliary labels. Approvals are recorded
in `guard_regression_candidate_decisions` (labeling-version bound) and
re-verified at export — superseded or conflicting approvals are
excluded and reported; approved-then-expired candidates export from
the stored approval-time snapshot. Same-fingerprint approvals for
different guard types merge into one multi-expectation case.
Investigation feedback is selection-biased and never enters
representative sampling or quality estimation; approving or rejecting
a candidate never affects the estimator. See
`docs/architecture/guard.md` → "Guard investigation feedback loop".

## Privacy

- No raw production conversations are uploaded to LangSmith
  automatically; restricted-origin cases are skipped by sync and by
  runners unless explicitly enabled and authorized.
- The unreviewed candidates file and the canonical fixtures contain
  no phone numbers, chat IDs, or real participant names — with one
  deliberate, owner-authorized exception: `real_same_name_other_target`
  preserves the real participant display names and the real configured
  child name of a production false positive, because its regression
  value (same-name identity misattribution) depends on the real name
  collision. It is restricted-origin (local-only, never synced).
- Local eval results are written under the Git-ignored
  `tests/evaluation/results/` directory.
- Ordinary pytest runs never make external API calls
  (`eval_*` markers are deselected by default).

## Baselines

See `BASELINE.md`. The current production analyzers
(`gpt-6-luna` by default) have **no frozen baseline yet** — see
`BASELINE.md` for the exact commands to establish one and the
promotion policy.
