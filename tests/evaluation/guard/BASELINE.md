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

## Prompt-cache prefix audit (2026-12-08)

### Verified request construction

Production Security is `SimpleSafetyAnalyzer`, not the retired
`LLMGuardAnalyzer`. Both analyzers send a static system message followed by
one user message (`guard_simple_analyzer.py:194-200`,
`guard_exposure_analyzer.py:126-132`). The old serialized user JSON put
`window` before `messages`, so the changing `window.end` (the current
`as_of` time) diverged before any history on repeat analyses of the same
chat/day. Exposure also put `incomplete_media_evidence` there; it can change
when enrichment status changes. Security's unresolved-prior-concern object
was already appended after the messages. The production builder and exact
field order are at `guard_simple_analyzer.py:335-367` and
`guard_exposure_analyzer.py:267-289`.

JSON is compactly emitted with insertion-order keys (`ensure_ascii=False`,
`separators=(",", ":")`) and no key sorting. Message `timestamp` and
enrichment version/error/retry metadata are not serialized. Message sender
identity is represented by canonical roles (not raw participant IDs/names);
Security also includes the child's configured name in stable metadata, while
chat name is not serialized. Each message has its ID, sender role, and
effective text in both analyzers; Exposure additionally includes per-message
`enrichment_status`. `GuardConversationBuilder` uses sorted participant IDs
to assign roles and attaches enrichment text to each message
(`guard_conversation.py:183-237`); the repository returns messages
chronologically (`postgres_chat.py:373-386`). Adding a sender may legitimately
reassign canonical participant roles for earlier messages, and an
edit/enrichment changes the affected message in place. Those changes must
invalidate the suffix rather than reuse stale input. The local-time current-day
window is built at `guard_conversation.py:148-158` and intentionally remains
unchanged; rollover replaces the prior-day message list.

The builders now order input as stable child/chat/timezone metadata, the
chronological messages, then changing window fields and Security's prior
concern. This keeps the longest unchanged history prefix when only the window
end changes or new messages append, while preserving current message content,
participant roles, media status and full-day semantics. On the deterministic
two-message fixture, changing only `window.end` increased the common
serialized prefix from 208 to 326 characters for Security and from 194 to 362
for Exposure. Appending a third message preserves 256 / 292 characters
respectively, through the previous final message and up to the array's `]` →
`,` transition. These are exact JSON-character counts, not token counts.
Regression tests cover dynamic windows, appends, participant-role changes,
edits, enrichment and day rollover. The downstream consumer audit found no
production lookup of `window.timezone`: `_chat_scope` reads only child/chat
IDs (`guard_judge.py:588-609`), evidence validation reads `messages`
(`guard_judge.py:570-585`), and the feedback-review path copies the snapshot
while extracting only window boundaries/counts
(`guard_parent_feedback_review_payload.py:438-538`). The only nested-timezone
occurrence was a test's synthetic judge snapshot; it now uses the production
shape. A regression test confirms that review preserves timezone at the top
level. Exact GPT-6 Luna token-prefix counts for historic production
request pairs are not available: raw prompts are intentionally not retained
and the public `tiktoken` mapping does not cover GPT-6 Luna.

### Exposure cache eligibility caveat

The 2026-12-04 Exposure evaluation reported 19,895 prompt tokens over 28
examples (about 711 tokens/request). OpenAI documents a minimum cacheable
prompt length of 1,024 tokens for GPT-5.6 and later, excluding hidden
provider system content. The baseline average is below that threshold, so
short-request eligibility is a plausible explanation for Exposure's zero
request hits independent of prefix stability. The aggregate baseline does
not include a per-request token distribution or production request bodies;
it does **not** establish that all Exposure calls are ineligible or prove the
production root cause. The Security average is about 1,369 prompt tokens
(102,666/75), above the threshold, which is consistent with—but does not
prove—its higher cache-hit rate. Because `window.end` preceded Security
history, a changing end time prevented reuse of the accumulated message
history; its reported 44.8% token hit rate is consistent with a stable system
prompt/metadata prefix being the main reusable portion, but telemetry cannot
separate system-prefix tokens from history tokens. Treat provider cache
telemetry as decisive.

### Implementation evaluation (2026-12-08)

The frozen remote datasets could not be read in this environment (LangSmith
returned 403/404), so the analyzer suites were run against the local canonical
Gold with uploads disabled. Exposure completed three repetitions over 28
examples: pooled full-contract 55/84 (0.655), compared with the recorded
single-repetition baseline 19/28 (0.679). Security's three-repetition local
run did not complete: it remained waiting on provider requests for over 19
minutes and was stopped without a score. The Security runner now supports
`GUARD_EVAL_UPLOAD_RESULTS=0` for local offline runs without a LangSmith
session. A one-case smoke on `simple_meetup_benign` completed with the updated
serializer: 2 checkpoints, 1 repetition, full-contract rate 2/2 (1.0). The
previous documented invocation without offline mode hit LangSmith `/sessions`
404 (`Reference dataset not found`) before producing a score. The existing
baseline records only
full-contract rates, not precision/recall/FP/FN; these metrics cannot be
compared to that historical run from the data currently available. Do not
interpret the Exposure difference as a regression without same-source
repetitions and decision-level metrics. Rerun Security and obtain decision
metrics before promoting this change.

### 24-hour post-deployment comparison plan

Do not deploy automatically. Once deployed, compare a complete 24-hour UTC
window against the supplied production baseline, separately for
`guard_security` and `guard_exposure`, with model, provider, price version,
status filters and telemetry coverage recorded. The user-provided baseline
is Security 99.4% request / 44.8% token hits / 17.7% net estimated savings;
Exposure 0% / 0% / -18.1%. These are observations from the prior period, not
promises about the new period.

For each component report:

- requests, telemetry coverage, request hit rate, and token hit rate (NULL
  cache telemetry stays outside hit-rate denominators, not a zero hit);
- provider-reported cache-read and cache-write input tokens;
- estimated input and total cost savings from the active rate card, separately
  from provider invoices/billed amounts;
- cache efficiency by elapsed-time bucket from Ops Center's existing
  `cache_elapsed_components` / `cache_elapsed_buckets` metrics;
- cache efficiency by input message-count bucket using
  `ai_usage_events.usage_details.input_message_count` (added by this change),
  with prompt-token volume and cache-telemetry coverage shown for each bucket;
- static system-prefix reuse versus conversation-history reuse only as an
  explicitly labeled estimate based on provider cached-token counts and a
  model-compatible tokenizer. If the GPT-6 Luna token boundary cannot be
  measured reliably, report the split as unavailable rather than infer it.

Compare the 24-hour figures with the baseline table above and the same
production filters. Keep measured read/write volumes distinct from list-price
savings estimates; make no savings claim until post-deployment telemetry is
available.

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
