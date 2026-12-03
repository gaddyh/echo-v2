# Echo Guard Evaluation

Guard evaluation is organized around a single canonical conversation
Gold set and LangSmith datasets. Every evaluation runs the actual
production components — no evaluation-specific prompts or simplified
analyzer behavior.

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
- `null` — genuinely uncertain; the analyzer answering `null` is the
  *correct* expectation (validated, never skipped).
- *absent expectation* — not labeled / not applicable; never scored.

Each canonical case carries: stable `case_id`, family, chat type,
split (`dev`/`holdout`/`candidate`), origin (privacy class:
`synthetic` / `reconstructed` / `real_pseudonymized`), source
provenance, stable message IDs, chronological checkpoints, and
optional Security and/or Exposure expectations per checkpoint. A case
that is unlabeled for one analyzer is simply never scored for it.

## Datasets (LangSmith)

| Dataset | Contents | Current local count |
|---|---|---|
| `echo-guard-security` | one example per Security-labeled checkpoint | 67 |
| `echo-guard-exposure` | one example per Exposure-labeled checkpoint | 20 |
| `echo-guard-security-judge` | generated judge cases (all variants) | 297 |
| `echo-guard-exposure-judge` | generated judge cases (all variants) | 80 |
| `echo-guard-incident-matcher` | self-contained assessment+history examples | 25 |

The workspace currently contains no `echo-guard-*` datasets (verified
with `--list`). Until the migration below is applied and verified, the
local canonical fixtures are the source of truth.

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
.venv/bin/python -m pytest tests/evaluation/guard/test_eval_security_judge.py -m eval_security_judge -v -s
.venv/bin/python -m pytest tests/evaluation/guard/test_eval_exposure_judge.py -m eval_exposure_judge -v -s
.venv/bin/python -m pytest tests/evaluation/guard/test_eval_incident_matcher.py -m eval_incident_matcher -v -s
.venv/bin/python -m pytest -m eval_guard -v -s          # everything
```

Isolation is structural and contract-tested: the Security evaluation
never constructs or invokes the Exposure analyzer, judges, or the
Incident Matcher — and symmetrically for every other suite
(`test_eval_runner_isolation_contract.py`).

### Dataset source and filters

Runners read local canonical Gold by default. After the LangSmith
migration is approved, set `GUARD_EVAL_SOURCE=langsmith` to evaluate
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
| `GUARD_EVAL_DATASET_VERSION` | frozen dataset tag / ISO datetime |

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
  answered concretely, or a confident label answered `null`)
- uncertainty accuracy over expected-`null` checkpoints
- role accuracy where labeled, category accuracy where labeled
- evidence failures (references outside the checkpoint prefix;
  required evidence not covered)

## Experiments and comparisons

Every run is a LangSmith experiment recording: component, model,
provider, reasoning effort, analyzer/prompt versions, prompt hash,
dataset name/version/split/source, git commit and dirty flag,
evaluation contract version, repetition count, and timestamp.
Per-example latency and token usage are captured where the provider
reports them (never invented).

Before/after a prompt change (the core workflow):

```bash
GUARD_EVAL_DATASET_VERSION=<frozen-tag> \
  .venv/bin/python -m pytest tests/evaluation/guard/test_eval_security_analyzer.py -m eval_security -v -s
# edit the prompt, then repeat against the same frozen version
```

Compare the two experiments in the LangSmith compare view (the
runner prints the experiment URL). Baseline promotion is an explicit
human decision — nothing advances automatically.

## Judges

Judge examples are generated from the canonical Gold (variants:
correct gold assessment, alternative valid reasoning, unsupported
reasoning, invalid evidence, wrong child role, incorrect decision,
incorrect uncertainty). The judge receives the original analyzer
input, the analyzer output under evaluation, and the production
analyzer policy — never Gold labels or corruption metadata; those
are used only by the deterministic comparator
(`test_guard_judge_eval_contract.py` enforces this).

Known coverage gaps (not invented around): Security Gold has no
expected evidence IDs, so correct-positive assessments are omitted;
Exposure Gold has no expected categories, so wrong-category variants
do not exist.

## Incident Matcher

Matcher examples keep assessment-history inputs (candidates
accumulated by the deterministic gold replay) rather than raw
conversations, so each example is independently evaluable while
preserving sequential semantics. Coverage: NEW / SAME / ESCALATION,
distinct simultaneous incidents, repeated assessments, closed
incident recurrence, and security/exposure independence. The
Incident Tracker integration tests (`test_incident_tracker_eval.py`,
`test_incident_tracker_e2e.py`) are preserved unchanged.

## Production feedback → Gold (future loop)

Planned quality loop (not implemented in this PR): production
assessment → parent feedback (`guard_parent_feedback`) or judge
finding (annotation queues / `guard_judge_review_events`) → human
review → approved canonical Gold example → regression evaluation.
Parent feedback and judge findings are *signals*, never automatic
Gold labels; human review decides expected behavior, and only
approved examples enter scored datasets. Approved examples will be
added by editing the canonical fixtures (or, post-migration, the
LangSmith dataset) with provenance retained.

## Privacy

- No raw production conversations are uploaded to LangSmith
  automatically; restricted-origin cases are skipped by sync and by
  runners unless explicitly enabled and authorized.
- The unreviewed candidates file and the canonical fixtures contain
  no phone numbers, chat IDs, or real participant names.
- Local eval results are written under the Git-ignored
  `tests/evaluation/results/` directory.
- Ordinary pytest runs never make external API calls
  (`eval_*` markers are deselected by default).

## Baselines

See `BASELINE.md`. The current production analyzers
(`gpt-6-luna` by default) have **no frozen baseline yet** — see
`BASELINE.md` for the exact commands to establish one and the
promotion policy.
