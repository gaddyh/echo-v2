# Pseudonymization evaluation datasets

Identity-pseudonymization evaluation data for Phase 2B (the
standalone `GuardPseudonymizationService` on the pinned
`guardmyteen_ai` runtime — `identity-pseudonymization-v3`).

## `identity_fixtures_v1.json`

The 23 synthetic identity-linking fixtures from the experimentally
validated guardmyteen experiment
(`experiments/evaluate_identity_detection.py` at the pinned commit
`4b36e35`), transcribed verbatim into the Echo dataset format
(`echo-identity-fixtures-v1`). Fully synthetic fictional data — no
production conversation content. Coverage: participant-name
references, monitored-child nicknames and typos, same-name
participants, Hebrew homonyms / prefixes / elongated names, external
people, ordinary-word/name collisions, explicit self-identification,
ambiguous references and coverage gaps.

The file pins EXPECTED behavior (status, per-role minimums, exact
transformed texts) for the Echo adapter; the prompts, plan validation
and deterministic replacement are the pinned package's own and are
never stored or recreated here.

## Production-derived identity gold (untracked, local only)

The privacy-scrubbed production identity gold
(`production-identity-gold-v3.json`) lives only in the local
guardmyteen repository (`datasets/private/`, git-ignored). It is NOT
copied into Echo. Run it locally through the Echo service with:

```bash
.venv/bin/python scripts/evaluate_guard_pseudonymization.py --live \
  --dataset /path/to/guardmyteen_ai/datasets/private/production_identity_gold_v3.json
```

The same restrictions as the guardmyteen harness apply: never upload
it anywhere without explicit authorization; it contains
production-derived (scrubbed) minor-adjacent content.

## Commands

```bash
.venv/bin/python scripts/evaluate_guard_pseudonymization.py                 # validate only — no model calls
.venv/bin/python scripts/evaluate_guard_pseudonymization.py --live         # synthetic fixtures, real model
.venv/bin/python scripts/evaluate_guard_pseudonymization.py --live --repeat 3
.venv/bin/python scripts/evaluate_guard_pseudonymization.py --live --baseline tests/evaluation/results/<previous>.json
```

Offline regression coverage (mocked providers, no API calls) lives in
the normal suite: `tests/services/test_guard_pseudonymization_service.py`,
`tests/evaluation/test_guard_pseudonymization_eval.py` and the
synthetic WAHA identity batch replay
(`tests/persistence/test_guard_pseudonymization_waha_replay.py`).

The recorded baseline for comparison is the guardmyteen experiment's
own evaluation record (the v3 experiment docs and the production-gold
reference checks); Echo runs are compared via `--baseline` against a
previous Echo `--output` file.
