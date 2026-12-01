# LangSmith Tracing Audit — Echo v2

**Audit type:** Read-only repository and documentation review
**Date:** 2026-12-01
**Scope:** Trace generation, billing amplification, production usage availability, privacy/retention, and optimization opportunities.
**Change policy:** No application code, configuration, or deployment settings were modified during this audit request. This report records the pre-refactor baseline; the implementation status addendum is separately labeled below.

## 1. Executive summary

- **LangSmith trace billing is by trace tree, not by run/span.** A root plus its child runs (including LLM calls) count as one trace unit. Counting every decorator or OpenAI call as an independently billable trace would overstate usage. [Official usage definition](https://docs.langchain.com/langsmith/view-usage)
- **WFM analysis is generally one root trace per worker operation.** `wfm.analysis` contains the WFM analyzer, automatic OpenAI run(s), optional summary rewrite, and optional WFM judge as child runs.
- **Guard has more root amplification today.** Security and Exposure analyzers have separate decorators and, when both execute, generate separate root traces because the Guard worker/processor has no traced parent. Guard judge calls happen later in an outbox worker, so each judge execution is another root; worker-level job retry can create another root.
- **No LangSmith trace sampling rate is configured in the repository.** LangSmith SDK tracing defaults to all traces. `LANGSMITH_TRACING` is the on/off control. There is no DEV-vs-PROD conditional in the source. `.env.example` defaults tracing off.
- **Judge execution sampling is distinct from trace sampling.** WFM judge is disabled by default. Guard security/exposure judge sample rates default to 100% when those judges are enabled. The random-audit default of 5% is an application evaluation setting, not a LangSmith trace sampling rate.
- **Privacy risk is material.** Some service runs have safe sanitizers, but the OpenAI wrapper can log full prompts/completions depending on environment; the custom tracing client explicitly disables input/output hiding. Unsanitized trace paths include WFM judge, Guard judge payloads, Green provider HTTP requests, Green ingestion message text/identifiers, mini-app metadata, and scheduling actions. Green API URLs are constructed with tokens in the path, and the traced Green request helper does not apply its available sanitizer.
- **Judge feedback is a likely extended-retention source.** `langsmith==0.13.0` defaults `Client.create_feedback(..., extend_trace_retention=True)`, and WFM/Guard calls omit the flag. This is a plausible cause of the 2.11 LSU upgrades. Annotation-queue item calls default to no upgrade. Workspace/project defaults and automation/evaluator configuration remain unknown.
- **The stated 7-day retention rule conflicts with the checked-in public privacy notice.** The current notice describes messages retained while the account is active, and some feedback conversation snapshots up to 90 days. Confirm which policy is authoritative before relying on a 7-day assumption.
- **Production run counts are unavailable here.** No LangSmith credentials/project identifiers, database URL, or MCP integration were available. Only the billing totals supplied in the request could be reconciled.

## 2. Current tracing architecture

```text
                         LANGSMITH_TRACING=true
                                  │
                   ┌──────────────┴──────────────┐
                   │                             │
        @traceable service runs          shared wrap_openai client
        (tracing_client or default)       (chat-completion calls)
                   │                             │
                   └──────────────┬──────────────┘
                                  │
                    root run + nested child runs
                    = one billable trace tree
                                  │
                         LangSmith project
             LANGSMITH_PROJECT (example: echo-v2-local)
                                  │
              retention tier / upgrades configured in
                     LangSmith, not by Echo code

WFM:
 worker._process_chat [wfm.analysis ROOT]
   ├─ processor / media processing
   │    └─ eligible OpenAI media calls [children]
   ├─ LLMWaitingForMeAnalyzer.analyze [wfm.llm_analyze child]
   │    └─ OpenAI completion [child]
   ├─ optional SummaryRewriter.rewrite [child]
   │    └─ OpenAI completion [child]
   └─ optional AnalysisJudge.judge [wfm.judge child]
        └─ OpenAI completion [child]
        └─ feedback attaches to existing run; queue item references a run

Guard:
 Guard worker [not itself traced]
   ├─ security analyzer [guard.analyzer.security ROOT]
   │    └─ OpenAI completion [child]
   ├─ exposure analyzer, when applicable [separate ROOT]
   │    └─ OpenAI completion [child]
   └─ asynchronous judge jobs
        ├─ Security judge [guard.judge ROOT; retries can make later roots]
        └─ Exposure judge [guard.judge ROOT; retries can make later roots]

Other service/event traces:
 webhook, provider HTTP, onboarding, mini-app actions, digest,
 scheduling, feedback and Baileys state events
 → root when no active trace; child when invoked within one.
```

A `@traceable` function establishes a root when no active trace exists, and a child when called under an active trace. Project assignment and retention are separate concerns. The source reads `LANGSMITH_PROJECT`; `.env.example` uses `echo-v2-local`. `LANGSMITH_PROJECT_ID` is also passed as a session/project identifier for feedback and annotation-queue operations. Production project/workspace values are unknown. See `src/echo_v2/observability/tracing.py:36-45`, `src/echo_v2/app/main.py:145-183`, and `.env.example:113-125`.

## 3. Complete trace inventory

**Retention column interpretation:** the code does not set a retention tier per trace. The actual base/extended tier is determined by LangSmith project/environment settings or a later qualifying action. “Root/child” is contextual: a decorated run is a root if no active trace exists, otherwise it is a child.

| Component | Source file and function / trace name | Mechanism and trigger | Sampling, project, root/child, retention |
|---|---|---|---|
| **WFM worker** | `src/echo_v2/services/chat_analysis_worker.py`, `ChatAnalysisWorker._process_chat` → `wfm.analysis` (`:639-645`) | `@traceable` with safe correlation inputs and status output. Called for each due, non-excluded chat processed by the WFM worker. | LangSmith default (all); root for normal background operation. Empty/failed/stale runs can still be represented. Starts only when `CHAT_ANALYSIS_ENABLED=true` (`app/main.py:1616-1625`). Project/tier are runtime/LangSmith configuration. |
| **WFM analyzer** | `src/echo_v2/services/waiting_for_me_analyzer.py`, `LLMWaitingForMeAnalyzer.analyze` → `wfm.llm_analyze` (`:222-228`) | `@traceable` with sanitized service inputs/outputs; shared OpenAI client wrapper automatically traces chat completions. | Normally child of `wfm.analysis`; may be root in standalone scripts/evaluation. No explicit LangSmith sampling. Empty messages return uncertain before an LLM request but still produce the decorated run if called. |
| **WFM summary rewrite** | `src/echo_v2/services/summary_rewriter.py`, `SummaryRewriter.rewrite` → `wfm.summary_rewrite` (`:109-145`) | Decorator plus wrapped OpenAI call. Triggered only for a non-empty summary on `WAITING_FOR_ME`. | Normally child of WFM root. No explicit sampling or tier setting. |
| **WFM judge** | `src/echo_v2/services/analysis_judge.py`, `AnalysisJudge.judge` → `wfm.judge` (`:160-168`) | Decorator, wrapped OpenAI call, then feedback attached to active WFM analysis root; optional annotation-queue item references the judge run (`chat_analysis_worker.py:720-764`). | Disabled by default (`WFM_JUDGE_ENABLED=false`); when enabled, runs after a committed analysis whenever conversation input exists, regardless of true/false/null verdict. Normally child of `wfm.analysis`. Feedback/queue calls do not themselves create a new model trace. |
| **Legacy Guard analyzer** | `src/echo_v2/services/guard_analyzer.py`, `LLMGuardAnalyzer._analyze_core` (`:252-324`) | No service decorator; the OpenAI completion is automatically traced by the shared wrapper. | Wrapper-generated root if no parent trace. Used in the legacy/shadow path; that worker requires `GUARD_SHADOW_ENABLED` and chat analysis, unless simple Guard is active (`main.py:1620-1625`). |
| **Guard Security Analyzer** | `src/echo_v2/services/guard_simple_analyzer.py`, `SimpleSafetyAnalyzer.analyze_with_raw` → `guard.analyzer.security` (`:176-213`) | `@traceable` with sanitized service input/output; OpenAI completion becomes a child. | Root in the current untraced Guard worker. Default trace sampling (all). Empty context returns before provider call but still makes the decorated service run if invoked; incomplete-media-only path can skip this function. |
| **Guard Exposure Analyzer** | `src/echo_v2/services/guard_exposure_analyzer.py`, `ExposureAnalyzer.analyze_with_raw` → `guard.analyzer.exposure` (`:111-144`) | Same mechanism as Security Analyzer. | Separate root when requested (notably applicable group chats); may be skipped when exposure is not applicable. Default trace sampling. Empty context can still create the service run without an LLM call. |
| **Guard Security/Exposure Judges** | `src/echo_v2/services/guard_judge.py`, `GuardJudge.evaluate` → `guard.judge` (`:330-349`) | `@traceable` with explicit input/output processors. OpenAI provider uses the wrapped client; Google provider does not produce an OpenAI-wrapper child. Worker records feedback and may enqueue the existing run (`guard_simple_worker.py:658-695`). | Disabled by default. When enabled, `GUARD_SECURITY_JUDGE_SAMPLE_RATE` / `GUARD_EXPOSURE_JUDGE_SAMPLE_RATE` default to `1.0` (`main.py:708-732`). Eligibility excludes no messages, `model == "none"`, `llm_skipped`, or sample miss (`guard_simple_worker.py:474-517`). Each outbox evaluation is a root; a later job retry may produce another root. |
| **Guard incident matching** | `src/echo_v2/services/incident_matcher.py`, `IncidentMatcher._match_with_llm` → `guard.incident_matcher` (`:188-234`) | Decorator plus wrapped OpenAI call when there are existing incidents to compare; no LLM call when there are no incidents. | Root without an active parent. No explicit sampling. |
| **Media analysis** | `src/echo_v2/services/media_summarizer.py`, `OpenAIMediaSummarizer` and helper completion calls (`:262-360`, `:493-523`, `:623-680`, `:683-720`) | No service-level decorator; OpenAI image/document/link completion is traced by `wrap_openai`. Media can be enriched eagerly during ingestion or as part of WFM/Guard preparation. | Child if called under active trace; otherwise wrapper call can be a root. OpenAI image/PDF inputs may include base64 media. Gemini video, direct Gemini video-link analysis, and Modal audio transcription are not LangSmith-instrumented in those provider paths (`gemini_video_summarizer.py:115-153`; `transcription.py:1-8`). |
| **Time parser** | `src/echo_v2/services/time_parser.py`, `LLMTimeParser.parse` (`:125-144`) | No service decorator. Wrapped OpenAI completion only after regex parsing fails and LLM fallback is used. | Root if no active trace, otherwise child. No explicit sampling. |
| **Green ingestion** | `src/echo_v2/app/webhooks/green.py`, `ChatEventDispatcher.dispatch` → `wfm.ingest.green` (`:171-183`) | Decorator with `safe_ingest_green_inputs` / output processor. | Root absent a parent; can be child under an outer request trace. The current input processor preserves message text and raw participant identifiers; see Privacy. |
| **Dialog360 webhook** | `src/echo_v2/app/webhooks/dialog360.py`, both webhook route handlers → `wfm.webhook.dialog360` (`:211-235`) | Decorated request handlers with webhook input/output processors. | Usually root. Two route aliases share the trace name. Runtime project and LangSmith tier apply. |
| **Green HTTP client** | `src/echo_v2/integrations/green/client.py`, `GreenClient._request_json` → `wfm.http.green` (`:368-382`) | Direct decorator on provider request helper; no sanitizer is passed. Triggers for Green API calls. | Root or child depending on context; default trace sampling. Potentially includes URL, JSON request body, and returned JSON. |
| **Dialog360 HTTP failure** | `src/echo_v2/integrations/dialog360/client.py`, `_trace_http_failure` → `wfm.http.dialog360` (`:36-58`) | Explicitly emits a run on failed Dialog360 requests; sanitized inputs and classified error. | Root or child depending on context. Routine successful requests are not traced by this helper. |
| **WFM feedback/actions** | `src/echo_v2/services/feedback_handler.py`, `FeedbackHandler.handle` → `wfm.feedback.handle` (`:150-156`); `src/echo_v2/services/feedback_service.py` action methods (`:247-300`, `:492-660`) | Decorators on feedback handling and `handled`, `snooze`, `dismiss_not_waiting`, `dismiss_not_interested`, `done`, `dismiss_with_reason`. | Default tracing behavior. Action runs may be children of feedback handling or independent roots. These action decorators do not use the safe action sanitizers currently present in `observability/sanitizers.py`. |
| **User false-positive review** | `src/echo_v2/services/feedback_service.py`, `_trace_user_false_positive` → `wfm.user_false_positive` (`:817-859`) | Creates a trace with conversation snapshot and analyzer outcome when a result exists and `USER_ANNOTATION_QUEUE_ID` is configured; then queues the trace (`:862-915`, `:996-1007`). | A separate trace root in the async task unless context propagates. Conversation is intentionally in trace inputs. Queue operation itself does not create another model trace. |
| **Mini-app** | `src/echo_v2/services/waiting_list_action_service.py`, `_trace_button_click` → `wfm.miniapp.button_click`; dynamic `_trace_button_outcome` → `wfm.miniapp.action.{button}` / `.failed` (`:322-395`); `src/echo_v2/services/waiting_list_token_service.py`, `_trace_miniapp_opened` → `wfm.miniapp.opened` (`:22-24`) | Decorated event traces for successful/failed actions and opening the app. | Default all. Root when independent, child if an active trace context is present. Click traces can attach raw phone/name metadata. |
| **Onboarding and digest** | `src/echo_v2/services/onboarding.py`, dynamic `wfm.onboarding.{event}` (`:479-488`); `src/echo_v2/services/digest_worker.py`, `wfm.digest.sent` (`:53-55`) | Event emitters on onboarding funnel transitions / successful digest send. Onboarding uses `asyncio.create_task`. | Root if no active parent; task context may propagate a parent. Default all. Onboarding event metadata hashes user ID. |
| **Baileys connection state** | `src/echo_v2/services/baileys_connection_state_consumer.py`, `_trace_connection_state` → dynamic `guard.baileys.state.{status}.{runtime_state}` (`:27-45`) | Decorated event trace with safe input/output fields. | Root or child depending on context; default all. |
| **Scheduling** | `src/echo_v2/services/scheduling.py`, `SchedulingService.execute` → `wfm.scheduling.execute` (`:186-203`); `_execute_bot_send` → `wfm.scheduling.bot_send` (`:253-259`) | Outer scheduled-action trace; bot-send sub-operation is separately decorated and sanitized. | Outer root/child depends on context; bot-send is normally a child. Outer `execute` has no sanitizer. |
| **Development/evaluations/tests** | `scripts/trigger_analysis.py` (`:68-98`); `scripts/verify_user_annotation_queue.py` (`:28-39`, `:173-200`); opt-in Guard judge evaluation (`tests/evaluation/guard/guard_judge_eval_harness.py:337-375`) | `trigger_analysis` honors tracing flag. Queue verifier forcibly enables tracing and visible inputs/outputs. Guard eval invokes decorated judge and can add feedback. | Manual/opt-in but can use the configured real project and data. Guard eval tests are marked and excluded from normal pytest selection; see `tests/evaluation/guard/README.md:108-115`. Most setup/dashboard scripts make management API calls, not trace runs. |

Cross-cutting automatic instrumentation is `wrap_openai` in `app/main.py:145-183`; it covers shared OpenAI chat-completion calls for WFM, Guard, media, time parser, and other injected users of that client. Calls become child runs when an active service trace exists; otherwise they can be roots. The wrapper does not create a second billable trace when correctly nested under an existing root.

## 4. Trace amplification and billing rules

### Official billing unit

LangSmith's official usage docs define a trace as a root-level run plus all child spans, counted as **one billable trace**. Individual spans, token counts, and model calls do not count separately toward base trace usage. The invoice has a base trace charge and an additional extended-retention upgrade charge. See [View usage](https://docs.langchain.com/langsmith/view-usage) and [Usage and billing](https://docs.langchain.com/langsmith/usage-and-billing).

### Expected roots per logical execution

| Operation | Expected roots per execution | Explanation |
|---|---:|---|
| WFM analysis, no reprocessing | **1** | `wfm.analysis` root; `wfm.llm_analyze`, OpenAI calls, optional rewrite, and optional WFM judge are children. |
| WFM empty-context analysis | **1**, if `_process_chat` runs | Analyzer returns before an LLM call, but decorated service runs still occur. If WFM judge is enabled, current code can still call it on a committed result because it checks conversation input existence, not whether messages are present. |
| Guard security only | **1** analyzer root | Up to two provider call child runs with `max_retries=1`. A pre-analyzer skip (e.g. incomplete media) can avoid that trace. |
| Guard security plus exposure | **2** analyzer roots today | Security and Exposure are separately decorated, and there is no traced Guard parent joining them. Exposure is conditional. |
| Guard analyzer plus asynchronous judge(s) | **1 root per judge job execution, in addition to analyzer roots** | Judges execute later in a background outbox worker, outside analyzer trace context. |
| Guard judge retries | **one root for in-method retries; potentially more roots for later job retries** | Default `GUARD_JUDGE_MAX_RETRIES=1` means up to two provider attempts per evaluate invocation. Outbox job retries re-invoke the decorated `evaluate`, yielding new roots. |
| WFM judge | **0 additional roots in normal WFM flow** | It is a child of `wfm.analysis`. Feedback and queue API calls reference existing runs. |
| Feedback/annotation API operations | **0 new model roots** | `create_feedback` and annotation queue item APIs do not themselves create LLM trace trees. A separate decorated false-positive trace is a root. |

Relevant source: `chat_analysis_worker.py:678-764`, `guard_simple_worker.py:241-323`, `guard_simple_worker.py:474-517`, `guard_simple_worker.py:592-620`, `guard_simple_worker.py:658-695`.

### Retry / result / skip details

- Guard Security and Exposure analyzers have an explicit retry loop with default `max_retries=1`; provider/validation attempts are multiple child LLM runs inside the same service-level trace. If the decorated function ultimately raises, its service run is failed.
- Guard judge retries inside one `evaluate()` call remain inside that root. A later outbox retry is a new `evaluate()` invocation and root. The default job cap is two attempts in the worker path (`guard_simple_worker.py:612-616`); configured provider retry cap is up to three retries (`main.py:726`).
- WFM analyzer has no explicit retry loop around its output JSON parse; invalid output can fail the trace. A later worker reattempt, if the chat remains due, is a new `_process_chat` root.
- WFM judge catches provider call errors and returns a fallback score; malformed JSON can similarly map to a fallback score. The service-level judge run may therefore look successful even where the child provider call or parsed result was not useful.
- A true/false/null output does not suppress WFM trace creation. If WFM judge is enabled, committed results with conversation input are judged irrespective of the decision value.
- Guard empty input can create a decorated analyzer run with no LLM request. Guard judge job creation explicitly excludes empty conversations, model `none`, and `llm_skipped` results.
- Excluded WFM service chats are drained before `_process_chat`, so they do not create a WFM analysis trace (`chat_analysis_worker.py:583-615`).

## 5. Production usage and billing reconciliation

### Production data availability

A read-only query of the last 24 hours, 7 days, or 30 days was **not possible in this environment**. No LangSmith API key, workspace/project ID, database URL, or configured MCP server was available. I did not read or print any credential values. The repository had `.env.example` but no production environment file. The LangSmith API requires organization permissions for granular usage and run-query access; those were unavailable.

Unavailable metrics: root traces by component, child runs, success/failure rates, extended retention by component, per-user trace averages, average traces per logical operation in production, active-user denominator, and monthly trace cost per user. Official LangSmith granular usage supports daily counts by project/user/workspace/tier; run/trace queries are needed for run status and tree details. See [Granular usage](https://docs.langchain.com/langsmith/granular-usage). Its time buckets are day-granular, so an exact rolling 24-hour success/failure report must use run-level timestamps.

### Supplied billing statement

| Billing item | Amount |
|---|---:|
| Base trace usage | 45.24 LSU |
| Free allocation | −25 LSU |
| Billable base | 20.24 LSU = $20.24 |
| Extended-retention upgrades | 2.11 LSU = $2.11 |
| **Tracing total for the supplied figures** | **$22.35** |

The arithmetic reconciles exactly. The statement alone does not identify root trace counts or component attribution. Whether the supplied statement represents precisely one monthly period was not specified.

### Extended-retention cause

**Important SDK detail:** the repository pins `langsmith==0.13.0`, and the exact v0.13.0 SDK source defines `Client.create_feedback(..., extend_trace_retention=True)` by default. Echo's WFM and Guard `create_feedback` calls omit the argument, so they **can upgrade** their trace trees. This is a plausible direct source of extended-retention usage and was missed in the first pass of this audit. LangSmith's current Python reference also documents this default. Echo's annotation-queue item calls omit `extend_trace_retention`; that API defaults to false. The refactor must pass `extend_trace_retention=False` on any retained feedback API call and queue item creation. Exact SDK source: <https://raw.githubusercontent.com/langchain-ai/langsmith-sdk/v0.13.0/python/langsmith/client.py> (the `create_feedback` signature); [current API reference](https://reference.langchain.com/python/langsmith/client/Client/create_feedback). Remote project retention, automation rules, online evaluators, and external/manual actions still cannot be inspected, so the 2.11 LSU cannot be fully attributed.

## 6. Privacy and retention

### Data that may reach LangSmith

| Data category | Finding |
|---|---|
| Raw WhatsApp messages / conversation context | **Yes on several paths.** The OpenAI wrapper may send prompt content. `AnalysisJudge.judge` is decorated without input/output processors. Guard judge’s `_trace_inputs` passes `serialized_input`, which contains the production conversation. The user false-positive trace stores the conversation snapshot in run inputs. |
| Child / participant identifiers | **Mixed.** WFM analysis and Guard analyzer service traces hash correlation IDs. Guard judge serialized input includes child/chat/message identifiers. Green ingestion preserves raw chat and sender IDs/name. Mini-app trace metadata may include raw phone and name. |
| System prompts | Can appear in OpenAI wrapper request inputs when inputs are not hidden. Service-level sanitized analyzer runs need not retain prompts, but other custom-client decorated runs do not have global hiding. |
| Analyzer outputs | Yes: raw OpenAI completions may be logged; Guard judge trace inputs include analyzer output. |
| Judge outputs | Yes: Guard judge output processor includes verdict, score, explanation, expected correction, and evidence IDs. WFM judge has no `process_outputs` sanitizer. |
| Evidence/message IDs | Yes in Guard judge inputs/outputs and potentially raw model prompts. Safe Guard analyzer service output does not include evidence IDs. |
| Media content | OpenAI image/PDF inputs can contain base64 content in wrapper runs if inputs are visible. Gemini video, direct Gemini YouTube, and Modal audio calls are not directly LangSmith-instrumented in these paths. Resulting summaries/transcripts may later be included in OpenAI prompts. |
| Provider secrets / request data | **Potentially.** `GreenClient._request_json` is directly decorated with no sanitizer applied (`green/client.py:370-382`). Green endpoint URLs are constructed with API tokens in path segments (`green/client.py:104-120`, `:162-200`); request body/response data can also be captured by the decorated helper. No credential values are included in this report. |

The custom client is explicitly instantiated as `Client(hide_inputs=False, hide_outputs=False)` (`observability/tracing.py:36-45`). `main.py` sets global OpenAI hide flags to false only when they were unset (`app/main.py:170-175`); the example environment explicitly sets both to true (`.env.example:113-125`). The production setting is unavailable. Even if global HIDE is true, it does not protect unsanitized runs sent via the custom client that explicitly disables HIDE.

Concrete privacy gaps:

- Guard judge `_trace_inputs` includes full `serialized_input`; `_trace_outputs` includes judge explanation/evidence IDs (`guard_judge.py:184-229`).
- WFM `AnalysisJudge.judge` has no process input/output sanitizer (`analysis_judge.py:160-168`).
- Green ingestion sanitizer explicitly keeps message text, raw chat ID, sender ID, and sender name (`observability/sanitizers.py:255-301`).
- Mini-app trace metadata can add raw `user_phone` and `user_name` (`waiting_list_action_service.py:322-352`).
- Green HTTP helper traces URL/body/response args without using the safe Green HTTP sanitizer (`green/client.py:370-382`; safe sanitizer exists at `observability/sanitizers.py:157-179`).
- `scheduling.execute` is decorated without a sanitizer and accepts an action containing message/chat data (`scheduling.py:186-203`).

### Retention conflict

Official LangSmith Cloud docs currently specify 14-day base and 180-day extended retention; BYOC/self-hosted defaults differ. LangSmith removes trace content after the retention period, but may retain some metadata for analytics/billing. [Official retention docs](https://docs.langchain.com/langsmith/usage-and-billing).

If Echo policy requires message content to be deleted within seven days, Cloud base retention is already seven days longer, and extended retention is substantially longer. However, the checked-in public privacy page currently states messages/metadata remain while the account is active and describes operational metrics for 30 days and feedback conversation snapshots up to 90 days (`src/echo_v2/app/static/privacy.html:31`). This conflicts with the seven-day premise and needs an authoritative policy decision.

Echo's Guard judge snapshot/evaluation retention defaults to 30 days (`app/main.py:739-744`, `guard_simple_worker.py:796-815`). That local DB retention is independent of LangSmith retention.

## 7. Cost projections

**Absolute estimates for 100, 1,000, 4,000, and 7,000 users are not verifiable** because the active-user denominator for the supplied usage period is missing. The following is a conditional model, not a measured forecast.

Let:

- `U0` = active users associated with the supplied usage statement (unknown);
- `X` = target cohort size; `r = X/U0`;
- the supplied statement represents one month;
- trace volume scales linearly with users;
- the full 25-LSU base free allocation remains available;
- random sampling scales extended units proportionally to the existing observed mix.

Then the per-cohort formula is:

| Target cohort | `r` | 100% sample: base / extended | 10% sample: base / extended | 5% sample: base / extended | 1% sample: base / extended |
|---:|---:|---|---|---|---|
| 100 users | `100/U0` | `max(45.24r−25,0)` / `2.11r` | `max(4.524r−25,0)` / `0.211r` | `max(2.262r−25,0)` / `0.1055r` | `max(0.4524r−25,0)` / `0.0211r` |
| 1,000 users | `1000/U0` | same formulas using row `r` | same | same | same |
| 4,000 users | `4000/U0` | same formulas using row `r` | same | same | same |
| 7,000 users | `7000/U0` | same formulas using row `r` | same | same | same |

Amounts are dollars using the supplied `$1/LSU` arithmetic and exclude seats/other LangSmith products. At the supplied current volume (`r=1`), 100% gives `$20.24 base + $2.11 extended`; 10% gives `$0 base + $0.211 extended`; 5% gives `$0 + $0.1055`; 1% gives `$0 + $0.0211`, assuming the full free base allocation is available. If the statement covers a different period, or the account's free allocation is partly consumed by other usage, these figures change.

For an outcome-aware option, let `w` be the fraction of traces that are incorrect verdicts or diagnostically relevant failures, and `p` the sample rate for other completed traces. The retained fraction is `w + p(1−w)`. Projected base usage is `45.24 × r × (w + p(1−w))` LSU, before applying the free allocation. The extended portion cannot be calculated without knowing which selected traces are upgraded and why.

### Outcome-based tracing feasibility

Outcome-based retention is **not available through ordinary up-front random sampling alone**: trace sampling normally decides whether to record before the outcome is known. It is technically feasible through deferred/manual submission after the outcome, or a custom buffered exporter. For that design, automatic OpenAI tracing must also be disabled for the execution; otherwise OpenAI calls may be emitted even when the service trace is deferred. Echo should preserve operational and quality measurements locally for all executions and submit sanitized LangSmith traces only for the selected outcomes. Official references: [sampling](https://docs.langchain.com/langsmith/sample-traces), [conditional tracing](https://docs.langchain.com/langsmith/conditional-tracing).

## 8. Optimization assessment and recommended target

1. **Separate tracing from execution.** Keep analyzer/judge execution rates unchanged. Apply LangSmith sampling/conditional tracing independently. Guard judge sampling is a quality-evaluation control, not a tracing-cost control.
2. **Deferred outcome-aware traces.** If all incorrect verdicts and relevant failures must be retained, decide after outcome and then submit a sanitized trace. Maintain Echo-side operational metrics and judge results regardless of LangSmith sampling.
3. **Empty/skipped traces.** Suppress tracing for deterministically empty/skipped runs while preserving analyzer/judge execution and lightweight local status metrics. WFM currently creates an analyzer trace even when its method returns early for no messages; Guard may similarly create an analyzer service run without a provider call.
4. **Consolidate Guard security/exposure roots.** Where they are one logical Guard operation, a parent trace around both could reduce two roots to one while retaining distinct child runs. Keep async judge jobs as separate traces for retry/reliability and correlate via assessment ID.
5. **Preserve WFM grouping.** WFM already uses one logical root with nested service and provider spans; removing nested spans will not reduce base trace units.
6. **Privacy hardening before production tracing.** Sanitize or exclude full conversation inputs, raw IDs, phone/name metadata, Green URLs/tokens, provider payloads, and media data. Global hide flags alone are insufficient because the separate tracing client disables hiding.
7. **Control retention explicitly.** Verify LangSmith project/environment tier, automation rules, and online evaluator retention settings. At audit time, WFM/Guard feedback calls omitted the SDK flag whose pinned default is `extend_trace_retention=True`; annotation queues default to no upgrade. The refactor explicitly passes `False` for feedback and queue items.
8. **Keep development tracing opt-in and isolated.** The implementation requires a non-production `ECHO_ENVIRONMENT` plus both explicit development tracing flags. The queue smoke script now requires explicit development/content approval and uses a specified result; production content export remains separately gated.
9. **Do not call nested spans “duplicate billable traces.”** Remove instrumentation only if it creates an unnecessary independent root or exposes data without quality/diagnostic value.
10. **Use Echo + provider dashboards for usage.** Echo `ai_usage_events` records provider attempts, usage, and costs; pipeline events capture operational results. OpenAI’s dashboard can reconcile OpenAI usage, but not Echo correctness outcomes or cross-provider totals. Keep LangSmith for sampled structure/quality investigations rather than duplicating provider telemetry.
11. **Verify sampling API against the pinned SDK.** `pyproject.toml` pins `langsmith==0.13.0`; confirm the deployed version supports the chosen sampling and conditional-tracing APIs before relying on current docs.

## 9. Prioritized implementation plan (recommendations only)

1. **Read-only production reconciliation:** export LangSmith granular usage for 24h/7d/30d by project and tier; query traces/runs for root counts and status; obtain active-user counts and actual billing period.
2. **Resolve retention policy:** determine whether the seven-day rule or the checked-in privacy notice is authoritative; confirm approved providers, content categories, and retention.
3. **Address data-exposure paths:** review Green HTTP, WFM/Guard judges, Green ingestion, mini-app metadata, scheduling, and OpenAI wrapper visibility; verify redaction with synthetic trace payloads.
4. **Inspect LangSmith-side upgrades:** confirm project/environment default tier, automation rules, online evaluators, datasets, and annotation-queue settings. Disable unintended upgrades; retain the cause of each extension for later audit.
5. **Add independent trace selection:** keep execution frequencies constant; select traces by random sampling and/or deferred outcome policy. Preserve incorrect verdicts and relevant failures without submitting every successful trace first.
6. **Reduce avoidable roots:** consider a Guard parent trace and no-trace handling for deterministic empty/skipped paths while retaining local operational metrics.
7. **Reconcile monthly:** compare LangSmith trace usage with Echo `ai_usage_events`, pipeline events, active-user counts, provider cost dashboards, and the invoice.

## 10. Sources and confidence

### Repository-verified findings

Source file/function references are in the trace inventory and sections above. Key sources include:

- `src/echo_v2/app/main.py:145-183`, `:655-668`, `:708-857`, `:1616-1625`
- `src/echo_v2/observability/tracing.py:1-45`
- `src/echo_v2/observability/sanitizers.py:136-301`
- `src/echo_v2/services/chat_analysis_worker.py:639-764`
- `src/echo_v2/services/waiting_for_me_analyzer.py:155-228`, `:242-317`
- `src/echo_v2/services/analysis_judge.py:160-226`
- `src/echo_v2/services/guard_simple_analyzer.py:176-213`
- `src/echo_v2/services/guard_exposure_analyzer.py:111-144`
- `src/echo_v2/services/guard_judge.py:184-229`, `:330-442`
- `src/echo_v2/services/guard_simple_worker.py:474-517`, `:592-715`, `:796-820`
- `src/echo_v2/integrations/green/client.py:104-200`, `:368-469`
- `src/echo_v2/app/static/privacy.html:25`, `:31`
- `.env.example:53-87`, `:113-133`

### Official LangSmith documentation verified

- [View usage: trace-tree unit and billing metrics](https://docs.langchain.com/langsmith/view-usage)
- [Usage and billing: retention tiers and automatic upgrades](https://docs.langchain.com/langsmith/usage-and-billing)
- [Granular billable usage API](https://docs.langchain.com/langsmith/granular-usage)
- [Sampling rates](https://docs.langchain.com/langsmith/sample-traces)
- [Conditional tracing](https://docs.langchain.com/langsmith/conditional-tracing)
- [Input/output masking](https://docs.langchain.com/langsmith/mask-inputs-outputs)
- [Annotation queue SDK](https://docs.langchain.com/langsmith/annotation-queues-sdk)

### Assumptions and unavailable facts

- Linear user-volume projections and the scaling of extended usage are assumptions, not observed production behavior.
- Active-user denominator and billing-period dates were not provided.
- Production LangSmith workspace/project settings, automation rules, evaluator configuration, trace counts, and exact cause of extended upgrades were inaccessible.
- The current public privacy notice differs from the stated seven-day limit; policy authority must be resolved.

## 11. Implementation addendum — retrospective evaluation refactor

This section describes the follow-up implementation in the current feature branch; sections 1–10 remain the audit of the pre-refactor baseline.

- Routine production decorators and automatic OpenAI wrapping are now behind `dev_traceable`, which requires a non-production `ECHO_ENVIRONMENT` plus both `LANGSMITH_DEV_TRACING_ENABLED=true` and `LANGSMITH_TRACING=true`. `LANGSMITH_TRACING=true` by itself does not enable routine traces.
- WFM judge disagreements/uncertainties, independent agreement audits, Guard judge outcomes, and supported user feedback are selected locally after core persistence. Selected cases become standalone LangSmith evaluation runs and are never attached to an existing production trace tree.
- Guard publication follows the existing persisted Guard judge outbox. WFM/user-feedback publication uses the new `evaluation_publications` outbox (migration `0075`), with idempotent case keys, stable run/feedback IDs, queue existence checks, bounded retries, and expiry clearing. Outbox content is cleared at seven days; terminal metadata rows are purged after 30 days. LangSmith calls run outside analyzer/judge/alert execution paths.
- Export inputs pseudonymize participant/message IDs and redact phone-like strings, email addresses, URLs, and recognizable secret patterns. This is not an anonymization guarantee: names, addresses, and other context can still appear in free text, so content export requires explicit approval.
- Production publishing defaults off and additionally requires content approval and `LANGSMITH_EVAL_RETENTION_VERIFIED=true`. It must remain disabled while the seven-day policy conflicts with LangSmith Cloud's documented 14-day base retention. This code cannot enforce a seven-day Cloud deletion period by itself.
- The publisher lazily constructs a dedicated LangSmith client with inputs/outputs visible only for selected, sanitized evaluation cases and SDK trace sampling fixed at 100%; routine development tracing uses a separate environment-configured client and remains hidden by default. This avoids client-level masks or sampling silently changing a selected evaluation case.
- Feedback and annotation-queue submissions explicitly request `extend_trace_retention=False`. The outbox also expires locally selected payloads no later than seven days after source execution, including when publication is disabled.
- Existing local Guard judge snapshot retention (30 days) and WFM feedback snapshot retention (up to the repository-configured period) were not shortened. The public privacy notice was not modified; the policy conflict remains for product/legal resolution.
- Production trace-volume reduction is an estimate: routine production trace trees should fall to zero, with only locally selected evaluation cases published after all gates are enabled. No production LangSmith metrics were available to calculate an absolute LSU or dollar reduction.
