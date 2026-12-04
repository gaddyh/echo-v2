# Echo Guard Evaluation Baseline

## Status

**First full-dataset baseline recorded on 2026-12-04 (gpt-6-luna).**

All five LangSmith datasets were synchronized with the canonical Gold
(including the two landing-page conversations from PR #171) and then
evaluated end-to-end, every example, in a single repetition each. The
results below are the recorded candidate baseline; per the promotion
policy they await explicit human review before being quoted as the
baseline of record.

The historical numbers below belong to the retired taxonomy-based
Guard analyzer (`LLMGuardAnalyzer` + signals/categories taxonomy),
whose harness and fixtures were removed in this cleanup (git history:
`guard_cases.py`, `guard_mvp_eval_cases.py`,
`guard_comprehensive_baseline.py`, `test_guard_eval.py`). They do not
describe `SimpleSafetyAnalyzer` or `ExposureAnalyzer` and must not be
quoted as current accuracy.

## Current baseline run (2026-12-04, gpt-6-luna)

One repetition per suite, `GUARD_EVAL_SOURCE=langsmith`,
`GUARD_EVAL_DATASET_VERSION=latest`, concurrency 2, report-only
(mismatches recorded, not asserted). Model `gpt-6-luna` for every
component (analyzers and matcher via `GUARD_LLM_MODEL_NAME`, judges
via `GUARD_JUDGE_EVAL_MODEL` — run-scoped overrides; no repository
configuration was changed).

| Component | Dataset | Examples | Full-contract | Rate |
|---|---|---:|---:|---:|
| Security analyzer | echo-guard-security | 75 | 68/75 | 0.907 |
| Exposure analyzer | echo-guard-exposure | 28 | 19/28 | 0.679 |
| Security judge | echo-guard-security-judge | 322 | 287/322 | 0.891 |
| Exposure judge | echo-guard-exposure-judge | 114 | 79/114 | 0.693 |
| Incident matcher | echo-guard-incident-matcher | 17 | 17/17 | 1.000 |

Usage and latency (per suite): Security analyzer 102,666 prompt +
19,720 completion tokens, avg 3.0 s/example (~$0.02 list-price
exposure at gpt-6-luna rates). Exposure analyzer 19,895 + 5,222
tokens, avg 2.3 s (~$0.005). Security judge 663,055 + 190,014 tokens,
avg 4.9 s, estimated cost $0.161 (price version 2026-11-18.1).
Exposure judge 164,823 + 72,174 tokens, avg 4.8 s, estimated cost
$0.053. Incident matcher avg 0.9 s (token usage not reported by the
matcher target). Total judge estimated cost ≈ $0.21, list-price
exposure only — the incentivized tier absorbs pilot volumes at ≈ $0
billed.

Known observations from this run:

- Security judge: 10 runs errored with "Guard judge cited IDs outside
  the analyzer input" — 9 on `behavior_private_image_threat`, 1 on
  `bullying_other_child` m24. These are scored failures (guardrail
  rejection), not verdict mismatches. The remaining 25 failures are
  spread across cases (largest: `peer_safety_012_ambiguous_age` 4/7,
  `landing_boy_video_humiliation` 4/12,
  `landing_girl_social_exclusion` 3/13).
- Exposure judge: 35 failures spread across 21 cases, largest
  concentrations `landing_boy_video_humiliation` (8/16, 5 verdict
  mismatches) and `peer_safety_003_protective_response` (4/6);
  15 verdict mismatches overall, the rest are failure-category-only
  misses.
- Single repetition: the commands below recommend 3× repetition for
  stability; this run is 1×. Repeat before promoting.

## Historical baseline (retired generation, October 2026)

- Analyzer: `LLMGuardAnalyzer`, prompt `v0.5-mvp-taxonomy`,
  taxonomy `v1`, 3 cases / 9 snapshots.
- Three consecutive runs each passed 9/9 snapshots (27/27 aggregate).
- Command at the time: `pytest -m eval_guard -v -s`.

## Establishing the current baseline

Run each suite against a frozen dataset version and record the
experiment URLs here after review. The 2026-12-04 run above was
executed once; repeat 3x for stability before promoting.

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
| Security analyzer | https://smith.langchain.com/o/dd83c8de-79fa-5f7e-b2e4-09a25cc5d946/projects/p/d98a6dc3-3de7-40e6-ab9e-79874a5a2f23 | 2026-12-04 | 0.907 | pending review |
| Exposure analyzer | https://smith.langchain.com/o/dd83c8de-79fa-5f7e-b2e4-09a25cc5d946/projects/p/3123ffff-3100-4767-a1cd-100a643ceef3 | 2026-12-04 | 0.679 | pending review |
| Security judge | https://smith.langchain.com/o/dd83c8de-79fa-5f7e-b2e4-09a25cc5d946/projects/p/fb76b1a5-9aa8-41fe-8a76-30d3e8ef1219 | 2026-12-04 | 0.891 | pending review |
| Exposure judge | https://smith.langchain.com/o/dd83c8de-79fa-5f7e-b2e4-09a25cc5d946/projects/p/c2c57483-08fa-42ec-878d-d3695da482a1 | 2026-12-04 | 0.693 | pending review |
| Incident matcher | https://smith.langchain.com/o/dd83c8de-79fa-5f7e-b2e4-09a25cc5d946/projects/p/9540d9dd-7bfd-4973-affb-bb19a41111b4 | 2026-12-04 | 1.000 | pending review |
