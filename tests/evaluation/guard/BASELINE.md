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
examples (about 711 tokens/request); that offline Gold set is shorter than
current production traffic. OpenAI documents a minimum cacheable prompt
length of 1,024 tokens for GPT-5.6 and later, excluding hidden provider system
content. Separately, the production telemetry supplied for this investigation
reports about 3,000 cache-write tokens per Exposure request. That is evidence
that production prompts reach the provider's cache-write path; the short
offline-example average does not explain production's zero cache reads.

The old payload's changing `window.end` appeared before the Exposure message
history and changed the request prefix between analyses. Together with
production cache writes but no reads, prefix instability is the leading
explanation to test, not a proven sole cause: elapsed-time expiry, cache
partitioning, and other provider cache-key conditions still need to be ruled
out against per-request production metrics. Security's offline average was
about 1,369 prompt tokens (102,666/75). Its `window.end` also preceded history,
so existing cache reads could reuse the stable system/metadata prefix without
reusing accumulated messages; the 44.8% token hit rate cannot separate those
parts. Treat provider telemetry by component and elapsed time as decisive.

### Controlled payload-order evaluation (2026-12-08)

Security and Exposure were evaluated against the same pinned remote LangSmith
Gold version (`2026-12-08T17:52:58+00:00`), model `gpt-6-luna`, three
repetitions, concurrency 2, report-only. `LANGSMITH_TRACING=false` remained
set; `GUARD_EVAL_UPLOAD_RESULTS=1` uploaded evaluation runs/feedback to the
experiments without enabling application traces. The legacy arm uses the
pre-change JSON order; the optimized arm uses the new order. The deterministic
evaluators count confusion metrics only for strict true/false expectations;
ambiguous and uncertain labels are excluded from TP/FP/FN/TN.

| Guard | Payload order | Predictions | TP | FP | FN | TN | Precision | Recall | Decision accuracy | Full contract |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| Security | Legacy | 225 | 42 | 0 | 0 | 130 | 1.000 | 1.000 | 0.9156 | 0.9022 |
| Security | Optimized | 225 | 42 | 0 | 0 | 134 | 1.000 | 1.000 | 0.9333 | 0.9156 |
| Exposure | Legacy | 84 | 25 | 0 | 11 | 22 | 1.000 | 0.6944 | 0.6667 | 0.6667 |
| Exposure | Optimized | 84 | 25 | 0 | 11 | 25 | 1.000 | 0.6944 | 0.7024 | 0.7024 |

Pooled across three repetitions, neither analyzer gained false negatives:
Security remained at 0/42; Exposure remained at 11/36. These are aggregate
counts, not a claim that every stochastic per-case prediction was identical.
Exposure's unchanged FN count with three more TNs and no execution failures
shows no aggregate negative-class regression in this comparison. The
2026-12-04 one-repetition candidate baselines remain Security 68/75 (0.907)
and Exposure 19/28 (0.679); they are not the control arm above.

The judge request payload ordering has unit coverage but no controlled judge
quality A/B result: the legacy Security judge evaluation was stopped at the
user's request, and neither judge's three-repetition quality comparison was
completed. No production judge flag was enabled. The request serializer is
shared by `_call()` and `estimate_max_call_cost()`
(`guard_judge.py:236-249`, `329-335`, `477-483`). The only consumers that parse
analyzer JSON read named fields (`guard_judge.py:578-609`); no downstream
consumer parses the outer judge request or depends on its key order.

### Incremental cache benchmark (2026-12-08)

The dedicated benchmark used the production analyzer/judge request builders,
`gpt-6-luna`, the default provider cache behavior, a single shared provider
organization, and identical three-stage conversations (3/18/44 messages) per
variant. Each stage appends messages and advances `window.end`; the long
Exposure request measured 3,476 input tokens. Security/Exposure judge calls
used the same optimized serialized analyzer input and output for both judge
payload orders. No cache key, TTL, model, provider, or invocation sleep was
changed. `LANGSMITH_TRACING=false`; the benchmark emitted only local aggregate
JSON and no LangSmith traces.

| Component | Order | Prompt tokens | Request hits | Token hit | Read tokens | Write tokens | Net list-price estimate | Latency median / P95 ms | Max provider-cached prefix tokens | Max shared payload chars |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| Security | Legacy | 7,863 | 3/3 | 45.6% | 3,585 | 4,269 | +$0.000216 | 11,946.53 / 12,195.51 | 1,195 | 269 |
| Security | Optimized | 7,863 | 3/3 | 60.9% | 4,788 | 3,066 | +$0.000354 | 9,888.69 / 11,421.22 | 2,398 | 4,883 |
| Exposure | Legacy | 6,073 | 0/2 eligible | 0% | 0 | 5,256 | -$0.000131 | 1,928.74 / 2,124.26 | 0 | 244 |
| Exposure | Optimized | 6,073 | 0/2 eligible | 0% | 0 | 5,256 | -$0.000131 | 1,738.86 / 1,963.90 | 0 | 5,308 |
| Security judge | Legacy | 10,059 | 0/3 | 0% | 0 | 10,050 | -$0.000251 | 2,874.70 / 3,456.81 | 0 | 5,159 |
| Security judge | Optimized | 10,059 | 0/3 | 0% | 0 | 10,050 | -$0.000251 | 3,286.25 / 3,860.83 | 0 | 10,835 |
| Exposure judge | Legacy | 8,097 | 0/3 | 0% | 0 | 8,088 | -$0.000202 | 3,040.71 / 3,292.85 | 0 | 5,616 |
| Exposure judge | Optimized | 8,097 | 0/3 | 0% | 0 | 8,088 | -$0.000202 | 2,805.63 / 3,215.74 | 0 | 7,384 |

Cache rates use provider-reported cache telemetry on eligible requests (1,024+
input tokens); Exposure's short stage (811 tokens) is excluded. Net savings are
`uncached list-price estimate - measured cache-aware list-price estimate` at
pricing version `2026-11-18.1`, not billed dollars. Write-only workloads show
negative estimated savings because the cache-write rate is a premium. Provider
`cached_tokens` is the reliable token count of the prefix actually read; the
GPT-6 Luna tokenizer is not public, so serialized prefix lengths above are
characters, not token counts.

Isolation caveat: one provider organization/cache namespace was used because no
separate OpenAI project/org was configured. Unique synthetic IDs avoid previous
conversation-content matches, and the legacy/optimized analyzer payloads diverge
before message history; judge payloads diverge before analyzer input. Thus the
shared system/static prefix can still be warm across arms, but conversation
history cannot cross the differing prefix boundary. Security's first eligible
probe read 1,195 cached tokens in both arms, so it was **not a fully cold
provider request**; that read is reported separately rather than treated as a
cold miss. No new Exposure or judge cache reads were observed. This benchmark
therefore shows a Security cache-token increase in this sample but no cache-read
improvement for Exposure or either judge; it is not evidence of production
savings.

LangSmith evaluation comparisons:

- Security legacy: https://smith.langchain.com/o/dd83c8de-79fa-5f7e-b2e4-09a25cc5d946/datasets/fb698d7a-1164-4119-a6b5-f932818f6ea2/compare?selectedSessions=39285a5b-ad85-4d5a-aa14-0803ad3cbc2e
- Security optimized: https://smith.langchain.com/o/dd83c8de-79fa-5f7e-b2e4-09a25cc5d946/datasets/fb698d7a-1164-4119-a6b5-f932818f6ea2/compare?selectedSessions=5828e593-92cb-4048-b67f-96d912d9620c
- Exposure legacy: https://smith.langchain.com/o/dd83c8de-79fa-5f7e-b2e4-09a25cc5d946/datasets/99852d76-ea46-4a01-bdce-874f5e94c8e2/compare?selectedSessions=e2a9c8bf-69a2-4663-a3a5-eaa2c8c358a3
- Exposure optimized: https://smith.langchain.com/o/dd83c8de-79fa-5f7e-b2e4-09a25cc5d946/datasets/99852d76-ea46-4a01-bdce-874f5e94c8e2/compare?selectedSessions=5e22b8c7-f1f6-48fc-9e05-e8865782c60f

Controlled three-repetition judge-quality evaluations are **not complete**. A
legacy Security judge run was started but canceled at the user's request; no
judge verdict metrics were captured. Both Security and Exposure judge A/B
quality results remain a merge/promotion prerequisite, and production judge
flags remain unchanged.

The former local smoke remains a separate 2-checkpoint run (2/2 full
contract); it is not used in the controlled comparison. Full baseline and
optimized analyzer results above were completed using the remote datasets now
visible to the configured LangSmith credentials. Judge-quality A/B evaluation
is not complete: the legacy Security judge run was started but stopped at the
user's request before a score; optimized Security and both Exposure judge
quality variants remain unrun. Production judges remain disabled.

Benchmark `2fba00c75d60` used a single incremental sequence per order and
component. Exposure input sizes were 811/1,786/3,476 tokens for short/medium/long;
only its short stage was below the 1,024-token threshold. Judge input sizes were
all eligible. P50/P95 are end-to-end call latencies. Cache-aware cost values are
list-price estimates at pricing version `2026-11-18.1`, not provider invoices.
Serialized-prefix columns are exact characters; GPT-6 Luna token boundaries are
not available offline.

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
