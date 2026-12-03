# Echo Guard Evaluation Baseline

## Status

**No current baseline exists for the production analyzers.**

The five LangSmith datasets were created, populated, and verified on
2026-12-03 (see README for links and frozen backups). No full-dataset
evaluation has been run yet — that is the next step, per the commands
below.

The historical numbers below belong to the retired taxonomy-based
Guard analyzer (`LLMGuardAnalyzer` + signals/categories taxonomy),
whose harness and fixtures were removed in this cleanup (git history:
`guard_cases.py`, `guard_mvp_eval_cases.py`,
`guard_comprehensive_baseline.py`, `test_guard_eval.py`). They do not
describe `SimpleSafetyAnalyzer` or `ExposureAnalyzer` and must not be
quoted as current accuracy.

## Historical baseline (retired generation, October 2026)

- Analyzer: `LLMGuardAnalyzer`, prompt `v0.5-mvp-taxonomy`,
  taxonomy `v1`, 3 cases / 9 snapshots.
- Three consecutive runs each passed 9/9 snapshots (27/27 aggregate).
- Command at the time: `pytest -m eval_guard -v -s`.

## Establishing the current baseline

Run each suite against a frozen dataset version and record the
experiment URLs here after review. Until then, no accuracy claim is
made.

```bash
set -a && . ./.env && set +a

# 1. Datasets are already migrated and frozen (2026-12-03). Re-export
#    only when the Gold changes:
.venv/bin/python scripts/sync_guard_datasets.py security \
    --export-frozen tests/evaluation/results/frozen_security.json

# 2. Run the production analyzers against the SAME frozen remote
#    version (repeat 3x for stability):
GUARD_EVAL_SOURCE=langsmith GUARD_EVAL_DATASET_VERSION=latest GUARD_EVAL_REPETITIONS=3 \
  .venv/bin/python -m pytest tests/evaluation/guard/test_eval_security_analyzer.py -m eval_security -v -s
GUARD_EVAL_SOURCE=langsmith GUARD_EVAL_DATASET_VERSION=latest GUARD_EVAL_REPETITIONS=3 \
  .venv/bin/python -m pytest tests/evaluation/guard/test_eval_exposure_analyzer.py -m eval_exposure -v -s
GUARD_EVAL_SOURCE=langsmith GUARD_EVAL_DATASET_VERSION=latest GUARD_EVAL_REPETITIONS=3 \
  .venv/bin/python -m pytest tests/evaluation/guard/test_eval_security_judge.py -m eval_security_judge -v -s
GUARD_EVAL_SOURCE=langsmith GUARD_EVAL_DATASET_VERSION=latest GUARD_EVAL_REPETITIONS=3 \
  .venv/bin/python -m pytest tests/evaluation/guard/test_eval_exposure_judge.py -m eval_exposure_judge -v -s
GUARD_EVAL_SOURCE=langsmith GUARD_EVAL_DATASET_VERSION=latest GUARD_EVAL_REPETITIONS=3 \
  .venv/bin/python -m pytest tests/evaluation/guard/test_eval_incident_matcher.py -m eval_incident_matcher -v -s

# 3. Compare repeated runs in the LangSmith compare view and inspect
#    per-checkpoint improvements/regressions.
```

Default model: `gpt-6-luna` (via the `GUARD_*_LLM_MODEL` /
`LLM_MODEL_NAME` variables — unchanged production configuration).

## Promotion policy

A new baseline is promoted only by explicit human decision after
reviewing the LangSmith experiments. A passing run does **not**
advance anything automatically. Record promoted experiments here:

| Component | Experiment URL | Date | Full-contract rate | Decision |
|---|---|---|---|---|
| — | — | — | — | pending first run |
