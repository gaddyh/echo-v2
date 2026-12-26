# CLI Command Reference

Verified, copy-paste-ready commands. Working directory is the repository
root unless stated otherwise. All commands assume the project venv
(`.venv/bin/...`). Load credentials first when a command needs them:

```bash
set -a && . ./.env && set +a
```

Safety legend (per command): **RO-local** (read-only, local),
**MUT-local** (mutates local state only), **RO-prod** (reads production
DB/services, writes nothing), **MUT-prod** (mutates production DB or
external services — explicit approval required), **COST** (incurs
external API costs), **UPLOAD** (uploads data to external services),
**USER-VISIBLE** (sends messages a real person can receive).

Guard evaluation commands: `tests/evaluation/guard/README.md` is the
authoritative reference (filters, env vars, dataset editing, expected
API call counts). This file summarizes and covers everything else.

## Environment setup

```bash
python3.13 -m venv .venv
.venv/bin/python scripts/install_dependencies.py dev  # CI uses the same installer
cp .env.example .env                      # then fill real values
docker compose up -d db                  # local Postgres 16 (echo:echo@localhost:5432/echo)
```

- Requires Docker daemon for persistence tests (Testcontainers) —
  not for `docker compose` itself.
- `pip install -e ".[dev]"` on Python 3.10 fails at dependency
  resolution (`langsmith>=0.16` needs ≥3.11); CI and production run
  Python 3.13.

For private dependency authentication and the Render build command, see
[Private GuardMyTeen dependency](operations/private-guardmyteen-dependency.md).

## Testing

```bash
.venv/bin/python -m pytest                                  # full suite (asyncio mode auto)
.venv/bin/python -m pytest --cov --cov-report=term-missing --cov-fail-under=95   # coverage gate
.venv/bin/python -m pytest --ignore=tests/services/test_media_e2e.py -q          # exclude real-API E2E
.venv/bin/python -m pytest 'tests/**/test_guard*.py' -q      # Guard unit tests
.venv/bin/python -m pytest --durations=30                    # slow-test investigation
```

- Guard review/persistence changes must also include
  `tests/services/test_guard_review_service.py`,
  `tests/persistence/test_postgres_guard.py`,
  `tests/persistence/test_postgres_guard_review.py` (Postgres
  Testcontainer + migrations).
- `tests/services/test_media_e2e.py` calls OpenAI/Modal/external HTTP
  when credentials and fixtures are present (COST when included).
- Default pytest run deselects all `eval_*` markers (see
  `pyproject.toml` `addopts`) — ordinary runs never call external
  APIs.

## Lint / format / type check

```bash
.venv/bin/ruff check src tests              # lint (CI runs this)
.venv/bin/ruff format src tests             # format (run on changed files before committing)
.venv/bin/ruff format --check src tests     # verify without writing
.venv/bin/mypy                              # strict mode, python_version 3.13 (CI runs this)
```

## Database migrations & local DB

```bash
docker compose up -d db                                  # start local Postgres (MUT-local)
.venv/bin/alembic upgrade head                          # apply migrations (MUT-local; MUT-prod if DATABASE_URL points at prod — approval required)
.venv/bin/alembic current                                # show applied revision (RO)
.venv/bin/alembic history                                # show revision graph (RO)
.venv/bin/alembic heads                                  # show head revision(s) (RO)
psql "postgresql://echo:echo@localhost:5432/echo"        # local DB shell (RO or MUT-local)
```

- Alembic reads `DATABASE_URL` at runtime (the URL in `alembic.ini`
  is a local default).
- Revision IDs do not always match filenames (e.g. file
  `0027_guardian_name_onboarding.py` → revision `0053_...`); reason
  via revision strings.
- No dedicated migration docs file; this reference and
  `docs/engineering-procedures.md` (Database & migration safety) are
  the procedure.

## Guard evaluation (real LLM calls — COST)

Authoritative reference: `tests/evaluation/guard/README.md`
(suites, filters, model env vars, expected call counts — 481 calls for
the five standalone suites; the `-m eval_guard` umbrella additionally
runs Incident Tracker e2e, several hundred more calls).

```bash
set -a && . ./.env && set +a
.venv/bin/python -m pytest tests/evaluation/guard/test_eval_security_analyzer.py -m eval_security -v -s
.venv/bin/python -m pytest tests/evaluation/guard/test_eval_exposure_analyzer.py -m eval_exposure -v -s
.venv/bin/python -m pytest tests/evaluation/guard/test_eval_security_judge.py -m eval_security_judge -v -s
.venv/bin/python -m pytest tests/evaluation/guard/test_eval_exposure_judge.py -m eval_exposure_judge -v -s
.venv/bin/python -m pytest tests/evaluation/guard/test_eval_incident_matcher.py -m eval_incident_matcher -v -s
.venv/bin/python -m pytest -m eval_guard -v -s            # everything incl. tracker e2e
```

Key filters/env (full table in the eval README):
`GUARD_EVAL_CASE_IDS`, `GUARD_EVAL_FAMILY`, `GUARD_EVAL_SPLIT`
(`dev`/`holdout`), `GUARD_EVAL_CASE_LIMIT`, `GUARD_EVAL_REPETITIONS`
(default 1), `GUARD_EVAL_CONCURRENCY` (default 2),
`GUARD_EVAL_REPORT_ONLY` (1 = never fail on mismatches),
`GUARD_EVAL_MIN_PASS_RATE`, `GUARD_EVAL_INCLUDE_REAL`,
`GUARD_EVAL_SOURCE` (`local` default / `langsmith`),
`GUARD_EVAL_DATASET_VERSION`, `GUARD_EVAL_UPLOAD_RESULTS`,
`GUARD_EVAL_INPUT_ORDER`, `GUARD_EVAL_REQUEST_TIMEOUT_SECONDS`.
Models: `GUARD_SIMPLE_LLM_MODEL`, `GUARD_EXPOSURE_LLM_MODEL`,
`GUARD_LLM_MODEL_NAME`, `LLM_MODEL_NAME`, `INCIDENT_MATCHER_LLM_MODEL`,
`GUARD_JUDGE_PROVIDER`, `GUARD_{SECURITY,EXPOSURE}_JUDGE_MODEL`,
`GUARD_JUDGE_EVAL_MODEL`, `GUARD_JUDGE_EVAL_REASONING_EFFORT`.

Prerequisites: `OPENAI_API_KEY`. Offline single-case smoke (still
calls the model):

```bash
GUARD_EVAL_SOURCE=local GUARD_EVAL_UPLOAD_RESULTS=0 \
GUARD_EVAL_CASE_IDS=simple_meetup_benign GUARD_EVAL_REPETITIONS=1 \
GUARD_EVAL_REPORT_ONLY=1 LANGSMITH_TRACING=false \
  .venv/bin/python -m pytest tests/evaluation/guard/test_eval_security_analyzer.py -m eval_security -v -s
```

Canonical dataset validation runs offline in the normal suite
(`tests/evaluation/guard/test_canonical_gold_contract.py` and the
other contract tests — no markers, no API calls).

## Identity pseudonymization evaluation (Phase 2B/2D; COST only with --live)

The standalone pseudonymization service (pinned
`guardmyteen_ai` identity-pseudonymization-v4 runtime — the unified P
identity namespace; see `docs/architecture/guard.md` → "Identity
pseudonymization service"). Default invocation is a LOCAL READ-ONLY
dataset validation — no model calls. `--live` runs the approved
synthetic identity fixtures (or an operator-supplied identity-gold
dataset via `--dataset`, e.g. the privacy-scrubbed guardmyteen
production identity gold or the Hebrew contrast pairs) through the
Echo service on the real model. Phase 2D adaptations: expected results
are pinned to the unified P namespace (external people draw the next
P label; same-name collisions become `P1/P2` /
`monitored_child/P1` alternative-identity tokens; `text_patterns`
cases accept exactly the correct representations); fresh scopes seed
`next_label` above every roster/sender label (the Phase 2A contract).
Safety class: EXTERNAL API COSTS with `--live` (23 cases × `--repeat`
model-backed pseudonymization runs); `--baseline <previous --output
file>` prints a category-level pass-rate comparison against a recorded
run. Live runs force `LANGSMITH_TRACING=false` (raw names never reach
a tracing service), require `OPENAI_API_KEY` +
`GUARD_PSEUDONYMIZATION_MODEL` (or `--model`), and write results only
under the git-ignored `tests/evaluation/results/` (or `--output`).
Offline regression coverage of the service runs in the normal suite
with mocked providers (no markers, no API calls), including the
synthetic WAHA identity batch replay.

```bash
.venv/bin/python scripts/evaluate_guard_pseudonymization.py                       # validate dataset only
.venv/bin/python scripts/evaluate_guard_pseudonymization.py --live --repeat 3    # synthetic fixtures, real model
.venv/bin/python scripts/evaluate_guard_pseudonymization.py --live \
  --dataset /path/to/production_identity_gold_v3.json --output /tmp/idgold.json
.venv/bin/python scripts/evaluate_guard_pseudonymization.py --live \
  --dataset /path/to/identity_contrast_pairs_v1.json --repeat 3
```

## Bot-chat (@bot) Cognitive Analyzer evaluation (COST)

`scripts/evaluate_bot_chat_cases.py` runs the `bot_ai` canonical Gold
cases (benign and child-distress Meta AI conversations, carrying the
`@bot` chat id so the production input serializes the
`chat_counterpart: ai_assistant` marker) through the REAL Cognitive
Analyzer — the pinned `guardmyteen_ai` runtime — against the real
model, comparing every checkpoint decision with Gold. Requires
`OPENAI_API_KEY`; multiple model calls per checkpoint per repetition;
writes results only under the git-ignored
`tests/evaluation/results/` (or `--out`). The recorded run and both
arms' results: `tests/evaluation/guard/BOT_CHAT_EDD_2026-12-26.md`.

```bash
set -a && . ./.env && set +a
LANGSMITH_TRACING=false .venv/bin/python scripts/evaluate_bot_chat_cases.py \
  --repetitions 3 --out tests/evaluation/results/bot_ai_cognitive_3x.json
```

## Live WAHA identity-batch replay (Phase 2D; COST + local DB mutation)

Replays the production-derived scrubbed
`waha-identity-replay-v1` fixture (guardmyteen
`datasets/private/`, local-only — never uploaded) through the REAL
Phase 2C ingestion stack: a throwaway migrated testcontainer Postgres,
the real Phase 2A/2B registries and services, the real batch
orchestrator and the real pseudonymization model. Validates the
fixture's per-message sender labels and transformed texts, identity
stability across batches/days/restarts, and the unified-namespace
`E1→P5` adaptation (pinned, documented in the script). Safety class:
EXTERNAL API COSTS with `--live` + LOCAL DATABASE MUTATION (the
throwaway container, or `--database-url` for a specific LOCAL scratch
database — never production; `DATABASE_URL` is neutralized around
migrations).

```bash
.venv/bin/python scripts/replay_waha_identity_batches_live.py \
  --fixture /path/to/waha_identity_replay_v1.json            # validate fixture only
.venv/bin/python scripts/replay_waha_identity_batches_live.py \
  --fixture /path/to/waha_identity_replay_v1.json --live     # full replay, real model
```

## Cognitive-pseudonymization paired evaluation (Phase 2D.3; COST only with --live)

Paired Cognitive Analyzer regression: the canonical cognitive gold
(the guardmyteen `experiments/cases` root — operator-supplied path,
never copied into Echo; the expansion is validated against a recorded
gold-run manifest) evaluated as arm A (exact original conversations,
legacy identity prompt) and arm B (the same conversations after actual
pseudonymization through the real service, stable-mode
`alternative_identities=True` prompt), `--repetitions` each, plus the
focused identity-reference fixture
(`tests/evaluation/pseudonymization/cognitive_identity_focus_v1.json`
— proposed labels pending owner approval). Default invocation
validates the gold expansion and fixture with zero model calls. Safety
class: EXTERNAL API COSTS with `--live`.

```bash
.venv/bin/python scripts/evaluate_cognitive_pseudonymization.py \
  --gold-root /path/to/guardmyteen_ai/experiments/cases \
  --manifest /path/to/cognitive_gold_manifest.json            # validate only
.venv/bin/python scripts/evaluate_cognitive_pseudonymization.py ... --live \
  --repetitions 3 --model gpt-6-luna                          # full paired run
.venv/bin/python scripts/evaluate_cognitive_pseudonymization.py --mode focus --live
```

## Stable-ingestion load and failure-injection tests (Phase 2D.4; COST only with --live pilot)

Measures the pseudonymization pipeline's actual latency/throughput/
cost on the real ingestion path and its behavior under model/DB
stress. Scenarios: `pilot` (optionally `--live` with the real model),
`scale` (50/500/7000 children, calibrated synthetic provider — the
7000 profile samples 700 and extrapolates, labeled), `slow-model`,
`rate-limit`, `outage` (with recovery/backlog-drain),
`db-slow`, `same-chat-concurrency`. Everything runs against a
throwaway testcontainer Postgres (or `--database-url` LOCAL scratch
database — never production). Results carry measured-vs-simulated
mode, percentiles, model calls, peak concurrency, registry growth and
list-price cost estimates.

```bash
.venv/bin/python scripts/load_test_waha_stable_ingestion.py --scenario pilot
.venv/bin/python scripts/load_test_waha_stable_ingestion.py --scenario pilot --live
.venv/bin/python scripts/load_test_waha_stable_ingestion.py --scenario scale --children 50
.venv/bin/python scripts/load_test_waha_stable_ingestion.py --scenario outage
```

## Waiting-for-me (WFM) evaluation suites (real LLM calls — COST)

```bash
set -a && . ./.env && set +a
.venv/bin/python -m pytest tests/evaluation/test_waiting_for_me_eval.py -m eval -v -s
.venv/bin/python -m pytest tests/evaluation/test_waiting_for_me_soc_eval.py -m eval_soc -v -s
.venv/bin/python -m pytest tests/evaluation/test_casual_eval.py -m eval_casual -v -s
.venv/bin/python -m pytest tests/evaluation/test_judge_eval.py -m eval -v -s
scripts/run_soc_test.sh 3                       # 3 repetitions of the SOC eval, averaged
.venv/bin/python scripts/run_six_cases.py       # 6 WFM sanity cases (prints decisions)
.venv/bin/python scripts/run_v41_focus.py      # 8 SOC focus cases
```

- Env: `OPENAI_API_KEY` (required), `LLM_MODEL_NAME` (default
  `gpt-4.1`), `WFM_PROMPT_VERSION`.
- Result files land in git-ignored `tests/evaluation/results/`.
- `run_soc_test.sh` writes result dirs and prints average accuracy.

## Evaluation analysis & cache-experiment scripts (COST unless noted)

```bash
.venv/bin/python scripts/diff_eval_runs.py --baseline <dir...> --candidate <dir...> [--json]
```
Offline comparison of WFM eval result dirs; classifies
FIXED/REGRESSED/UNSTABLE; exit 1 on NWM→WFM regression. RO-local.

(`benchmark_guard_prompt_cache.py` was removed 2026-12-13 with the
dynamic breakpoint machinery — the legacy vs optimized payload-order
question it benchmarked was settled 2026-12-08; findings in
`tests/evaluation/guard/BASELINE.md`.)

```bash
.venv/bin/python scripts/benchmark_guard_cache_structures.py --mode {growth,invalidators,delays,structure,summary} \
  [--candidate {A,P}] [--repetitions 3] [--concurrency 4] [--variants ...] \
  [--smoke] [--output /tmp/echo_guard_cache_structures.json]
```
Cache-structure benchmark, model `gpt-6-luna`. Modes `summary` /
`structure` are offline-only; others COST (real calls). Writes output
file (MUT-local). Variant `P` runs the exact production request-building
path with prompt caching on (the only arm valid as evidence about
production behavior); `A` is the production path with caching off. The
independently reconstructed structure arms (B/C5/C10/D/D10) and the
`routing` mode were removed with the dynamic breakpoint machinery
(2026-12-13); their recorded findings live in
`tests/evaluation/guard/BASELINE.md`.

```bash
.venv/bin/python scripts/evaluate_guard_long_day_cache.py [--dataset guard_long_day_sanity.json] \
  [--repetitions 5] [--concurrency 2] [--output /tmp/echo_guard_long_day_sanity.json] [--dry-run]
.venv/bin/python scripts/evaluate_guard_binary_ab.py
```
Guard cache/prompt-structure experiments (`evaluate_guard_binary_ab`
A/B-tests a strict-boolean Security prompt; no CLI args; output path
via `GUARD_BINARY_AB_OUTPUT`). All require `OPENAI_API_KEY`, force
LangSmith tracing off, write local JSON reports. COST + MUT-local.
Note: `security_challenge_gold.json` and `guard_long_day_sanity.json`
are untracked local inputs — not part of the standard harness.

```bash
.venv/bin/python scripts/rescore_guard_recorded_runs.py \
  --component {security,exposure,security_judge,exposure_judge} \
  --gold tests/evaluation/guard/gold/canonical_v1.json \
  --results tests/evaluation/results/<dump>.json [--results <dump2>.json ...] \
  [--cell-e-gold <other-gold.json>] [--compare-results <dump>.json ...] [--out report.json]
```
Offline rescoring of recorded Guard evaluation outputs (the
`GUARD_EVAL_RESULTS_JSON` dumps): scores recorded analyzer/judge
outputs against a canonical Gold file with zero LLM calls. Analyzer
reports include the abstention-aware metric suite (conditional
precision/recall, effective positive detection rate, decision
coverage, legacy-null counts by Gold class, per-repetition
mean/std/min–max, per-checkpoint stability); `--cell-e-gold`
restricts to unchanged singleton-binary checkpoints;
`--compare-results` adds per-checkpoint decision transitions. Judge
reports cover verdict agreement by variant group and
correction-decision accuracy. RO-local (reads dumps + Gold; writes
`--out` if given).

## LangSmith dataset & queue management

```bash
.venv/bin/python scripts/sync_guard_datasets.py --list                      # inspect workspace (RO)
.venv/bin/python scripts/sync_guard_datasets.py                             # plan all datasets (dry run, RO)
.venv/bin/python scripts/sync_guard_datasets.py security                    # plan one dataset
.venv/bin/python scripts/sync_guard_datasets.py --apply                     # MUT remote — approval required
.venv/bin/python scripts/sync_guard_datasets.py security \
    --export-frozen tests/evaluation/results/frozen_security.json [--as-of <tag|ISO>]
```
Env: `LANGSMITH_API_KEY`. Never deletes remote examples; never
overwrites `human_reviewed`; skips `real_pseudonymized` unless
`--allow-real-conversations` (privacy gate). Also honors
`GUARD_EVAL_CASE_IDS/FAMILY/SPLIT` filters.

```bash
.venv/bin/python scripts/export_guard_feedback_candidates.py [--queue-id <id>] [--output <path>] [--limit N]
.venv/bin/python scripts/export_guard_feedback_candidates.py --candidates [--output <path>]
```
Exports completed parent-feedback annotations as canonical-schema
candidate proposals. Dry-run default (prints); `--output` writes a
local file. RO remote. Env: `LANGSMITH_API_KEY`,
`GUARD_PARENT_FEEDBACK_ANNOTATION_QUEUE_ID`.

`--candidates` exports APPROVED regression candidates from BOTH
feedback sources (investigation human validations and representative
review labels) directly from PostgreSQL (`DATABASE_URL`; approvals from
`guard_regression_candidate_decisions`, keyed by conversation
fingerprint and guard type) — there is no unapproved export path.
Approvals are strictly re-verified while their label source lives (the
latest `human_review` event for investigation approvals, the current
`guard_review_samples` label for representative approvals —
representative labels survive evaluation retention, so post-expiry
corrections still supersede) — superseded or conflicting approvals are
excluded and reported, never silently exported; approved-then-expired
candidates export from the stored approval-time case snapshot
(explicitly reported). Same-fingerprint approvals for different guard
types merge into one canonical multi-expectation case. Read-only;
candidates never enter representative sampling or quality estimation,
and approving/rejecting a candidate never affects the estimator.

```bash
.venv/bin/python scripts/remove_guard_feedback_review_run.py --run-id <id> [--queue-id <id>]
```
Removes queue items referencing one run. MUT remote (deletion) —
approval required. Does not delete the run/project.

```bash
.venv/bin/python scripts/setup_annotation_queue.py                  # judge-disagreements queue
.venv/bin/python scripts/setup_user_annotation_queue.py             # user-false-positives queue
.venv/bin/python scripts/setup_guard_judge_queues.py                 # 3 guard judge queues
.venv/bin/python scripts/setup_guard_parent_feedback_queue.py       # parent-feedback queue (prints queue ID)
.venv/bin/python scripts/setup_langsmith_dashboard.py [section] [project_id] [org_id]
```
Idempotent queue/dashboard creation. MUT remote — approval required.
Env: `LANGSMITH_API_KEY` (+ `LANGSMITH_WORKSPACE_ID`;
dashboard: `LANGSMITH_PROJECT_ID`, `LANGSMITH_ORG_API_KEY` or
`LANGSMITH_API_KEY`, `LANGSMITH_ENDPOINT`). Each setup script prints
the queue ID to store in `.env`.

```bash
.venv/bin/python scripts/verify_langsmith_sdk_integration.py        # self-cleaning scratch dataset
.venv/bin/python scripts/verify_user_annotation_queue.py [result_id]
```
`verify_langsmith_sdk_integration` creates + deletes its own scratch
dataset (no LLM). `verify_user_annotation_queue` **uploads a real
conversation snapshot** to the annotation queue (UPLOAD — approval and
privacy review required; forces `LANGSMITH_TRACING=true`).

## Production investigation (read-only by default)

```bash
psql "$DATABASE_URL"    # explicit read-only: BEGIN; SET TRANSACTION READ ONLY; ... COMMIT;
```

```bash
.venv/bin/python scripts/connection_health_report.py <child-name-or-phone> [--days 14]
```
Per-child connection health: guardians, connection status, daily
message counts with gap detection, degraded episodes from the connector
`event_inbox`, ingestion lag, Guard coverage. RO-prod. Env:
`DATABASE_URL`. Exits if the name fragment matches multiple users.

```bash
.venv/bin/python scripts/rerun_production_snapshots.py
```
Re-runs the current WFM analyzer locally over stored production
`conversation_snapshot`s and diffs old vs new decisions. Reads prod DB
(RO-prod) + OpenAI calls (COST); writes
`tests/evaluation/results/production_rerun.json` (MUT-local). Env:
`DATABASE_URL`, `OPENAI_API_KEY`, `LLM_MODEL_NAME`, `WFM_PROMPT_VERSION`.

```bash
.venv/bin/python scripts/replay_guard_null_corrections.py \
    [--guard-type security] [--limit 100] [--since 2026-12-12] [--evaluations ID ...]
```
Read-only replay of historical judge null-correction evaluations using
their original persisted snapshots (exact `serialized_input`,
`analyzer_output`, `analyzer_policy`) under the currently deployed judge
prompt. Reads the production DB in an explicit read-only transaction
(RO-prod) + judge API calls (COST); never writes evaluations, review
events, or notifications — originals are preserved untouched. Writes a
decision-level report (no conversation text) under
`tests/evaluation/results/null_correction_replay/` (MUT-local). Env:
`DATABASE_URL`, `OPENAI_API_KEY`, `GUARD_JUDGE_EVAL_MODEL`,
`GUARD_JUDGE_EVAL_REASONING_EFFORT`, `LANGSMITH_TRACING=false` (refuses
to run with tracing enabled).

```bash
.venv/bin/python scripts/preview_ops_center.py
```
Serves the real Ops Center admin routes on a throwaway Postgres
testcontainer at localhost:8765 with seeded fake data. MUT-local
(container only). Requires Docker.

Ops surfaces (browser, admin session):
`GET /api/admin/guard/health` (Guard health dashboard + ops digests),
`GET /api/debug/guard/admin` (Operations Center snapshot, incl.
`ai_costs`/cache metrics), `/judge-agreement`, `/judge-evaluations`,
`/ai-executions`, `/errors`. RO-prod. See
`docs/operations/ops-center.md`.

Connector (Baileys) incidents: follow `BAILEYS_INCIDENT_COOKBOOK.md`.

## Production mutation (explicit approval required)

```bash
.venv/bin/python scripts/trigger_analysis.py [--chat <id> | --user <id> | --due] [--force] [--dry-run] [--no-judge] [--limit 20]
```
Runs the real chat-analysis worker (real LLM calls — COST; writes
analysis results to prod DB — MUT-prod; `--force` also updates
`next_analysis_at`). Env: `DATABASE_URL`, `OPENAI_API_KEY`,
`LLM_MODEL_NAME`, `JUDGE_MODEL_NAME`, `WFM_JUDGE_ENABLED`.

```bash
.venv/bin/python scripts/backfill_event_inbox_processed.py [--batch-size 5000] [--yes]
```
Backfills `whatsapp_connector.event_inbox.processed_at` from the
ledger. Dry-run default; `--yes` mutates the connector DB (MUT-prod —
approval). Env: `DATABASE_URL`.

```bash
.venv/bin/python scripts/remove_user_cleanly.py (--phone | --name) <q> [--include-children] [--yes]
.venv/bin/python scripts/delete_user_by_name.py <name-or-phone> [--yes]
.venv/bin/python scripts/delete_green_instance.py <id_instance>...
```
User/instance deletion. First two are dry-run by default and require
typed confirmation with `--yes`; deletion is destructive (MUT-prod —
approval). `delete_green_instance` has no dry-run. Env:
`DATABASE_URL`, `BAILEYS_CONNECTOR_URL/TOKEN`,
`GREEN_API_PARTNER_TOKEN`.

```bash
.venv/bin/python scripts/link_waha_session.py --session <name> (--user-phone <phone> | --user-id <id>) [--worker <worker_id>] [--status connected]
.venv/bin/python scripts/seed_guard_link.py --guardian-phone <p> --child-phone <p> --consent-confirmed
.venv/bin/python scripts/waha_reverify_child.py --phone <p> [--check]
.venv/bin/python scripts/issue_waiting_list_link.py <phone>
.venv/bin/python scripts/send_digest.py
.venv/bin/python scripts/e2e_waha_onboarding.py <phone> <step> [value]
.venv/bin/python scripts/add_test_active.py | scripts/add_test_active_3.py [base_url] | scripts/add_test_active_shayush.py
```
- `link_waha_session` / `seed_guard_link` / `issue_waiting_list_link`:
  MUT-prod (DB writes), no dry-run. `seed_guard_link` refuses without
  `--consent-confirmed`; it bypasses the consent challenge flow —
  approval required. `link_waha_session` also records the
  `waha_sessions` assignment with the same invariants as normal
  provisioning (`--worker` required for a new assignment: one row per
  user, session pinned to one registered worker, a `create_and_start`
  command enqueued in the same transaction — idempotent on re-run;
  refuses conflicting assignments; the agent's create reuses an
  existing session, no re-pairing).
- `waha_reverify_child --check` is RO-prod; without `--check` it
  enqueues a `get_status` command (MUT-prod).
- `send_digest`: **hardcoded production recipient** (see script
  source); sends real WhatsApp messages (MUT-prod, USER-VISIBLE).
- `e2e_waha_onboarding`: forges 360dialog webhook payloads against the
  deployed app (`ECHO_WEBHOOK_BASE_URL`, default production) using
  `D360_WEBHOOK_SECRET` — MUT-prod, USER-VISIBLE. Local-only with a
  local base URL + local secret.
- `add_test_active*`: insert fake waiting-for-me rows for hardcoded
  user IDs (see script source; one variant targets the production URL).
  MUT-prod.
- Env: `DATABASE_URL` (+ provider-specific vars per script).

## WhatsApp templates & onboarding helpers

```bash
.venv/bin/python scripts/create_digest_template.py
.venv/bin/python scripts/create_snooze_reminder_template.py
.venv/bin/python scripts/create_guard_alert_template.py
.venv/bin/python scripts/create_guard_parent_attention_template.py
.venv/bin/python scripts/create_guard_newsletter_alert_template.py
.venv/bin/python scripts/create_guard_parent_attention_feedback_templates.py [--print-only] [--template <name>]
.venv/bin/python scripts/create_guard_reconnect_template.py
.venv/bin/python scripts/create_guard_click_to_chat_link.py
.venv/bin/python scripts/send_guard_exposure_demo.py [--to ...] [--child-name ...] [--chat-name ...] [--summary ...] [--v2] [--send]
.venv/bin/python scripts/test_onboarding_intro.py <phone> <action>
```
- `create_*_template*` submit WhatsApp templates via 360dialog for
  Meta approval (MUT external — approval). `--print-only` on the
  feedback-templates script prints payloads without network (RO).
  Env: `D360_API_KEY`, `D360_API_BASE_URL`,
  `ECHO_WEBHOOK_BASE_URL`/`ECHO_BOT_PHONE` where applicable.
- `send_guard_exposure_demo` previews by default (RO-local, stubbed
  analyzers, no LLM); `--send` sends a real WhatsApp message
  (USER-VISIBLE, MUT external — approval). Env: `D360_API_KEY`.
- `create_guard_click_to_chat_link` prints a `wa.me` link (RO-local).
- `test_onboarding_intro` sends real onboarding messages; `start`/
  `consent` create a user and provision a real Green instance
  (MUT-prod, USER-VISIBLE — approval).

## Local demo & fixtures

```bash
scripts/run_guard_live_demo.sh [start|stop]   # local Postgres + app for /demo/guard/he (MUT-local; real analyzer → COST)
.venv/bin/python scripts/build_guard_demo_fixture.py <results.json> [--output src/echo_v2/app/static/guard_demo_scenarios.json]
.venv/bin/python scripts/generate_og_image.py  # regenerates committed og.png (MUT-local)
.venv/bin/python scripts/list_green_instances.py     # RO external (Green API)
.venv/bin/python scripts/connect_green.py <phone> <id_instance> <api_token> [--webhook-token <t>]  # MUT-prod (DB write)
```

## GitHub PR & CI

```bash
git switch main && git pull --ff-only origin main && git switch -c feature/<short-name>
git push -u origin feature/<short-name>
gh pr create --title "..." --body "..."
gh pr checks <PR_NUMBER>                  # CI status (required check: Test (Python 3.13))
gh run watch                              # follow the CI run
gh pr merge --auto --squash <PR_NUMBER>   # auto-merge after CI — see AGENTS.md merge policy
```

Never push feature work directly to `main`. CI = `ruff check` →
`mypy` → `pytest --cov-fail-under=95` on Python 3.13.

## Known CLI gaps (no command exists)

- No WAHA incident cookbook (Baileys has one).
- No read-only database role/proxy — production read discipline is
  procedural (read-only transactions).
- No LangSmith per-run deletion API (langsmith 0.16.7 SDK limitation).
- No Makefile/task runner; no `[project.scripts]` entry points — all
  CLIs are `scripts/*.py` files.

## WAHA batch shape statistics (Phase 2E; PRODUCTION READ-ONLY)

Extracts the ACTUAL production ingestion patterns from
`waha_event_inbox` as aggregates only (one explicit READ-ONLY
transaction, METADATA columns only — never `data`; no identifiers in
the output: batch-size/chats-per-batch/sessions-per-batch histograms,
chat-type mix by server suffix, direction mix, late-arrival share,
inter-batch gap distribution, agent latency percentiles, per-session
batch cadence, per-chat activity deciles). Requires
`WAHA_SHAPE_STATS_ALLOW_REMOTE=1` for a non-local (production)
database — a deliberate operator decision; the output stays local.

```bash
set -a && . ./.env && set +a
WAHA_SHAPE_STATS_ALLOW_REMOTE=1 .venv/bin/python scripts/extract_waha_batch_shape_stats.py
```

The pinned aggregate snapshot used by the replay builder is committed
at `tests/evaluation/pseudonymization/waha_batch_shape_stats_v1.json`.

## Production-shape replay fixture builder (Phase 2E; LOCAL ONLY)

Builds a `waha-production-shape-replay-v1` fixture (LOCAL-ONLY —
production-derived content, never upload): batch shapes drawn from the
pinned production aggregates; message content reused VERBATIM from
privacy-reviewed fixtures only (the production-derived identity gold
v3 — operator-supplied local path; the committed synthetic identity
fixtures; the canonical cognitive gold — operator-supplied local path;
the scrubbed WAHA identity replay v1 — operator-supplied local path).
No participant-name association is invented: the generator only
assigns synthetic sessions, chat ids, LIDs and timestamps. Includes
the dedicated cognitive-impact segment (each cognitive-gold case
ingested exactly once in its own scope) and the replay-v1 verbatim
block with its pinned expectations.

```bash
.venv/bin/python scripts/build_waha_production_shape_replay.py \
  --gold-v3 /path/to/guardmyteen_ai/datasets/private/production_identity_gold_v3.json \
  --replay-fixture /path/to/guardmyteen_ai/datasets/private/waha_identity_replay_v1.json \
  --cognitive-gold-root /path/to/guardmyteen_ai/experiments/cases \
  --batches 520
```

## Production-shape stable-ingestion live replay (Phase 2E Task 1; COST + local DB mutation)

Replays the fixture through the REAL stable-mode stack (throwaway
migrated testcontainer Postgres, real registries/services/orchestrator,
real model) and the agent's redelivery loop (compressed 1 s backoff;
the production 60 s schedule is extrapolated from the recorded attempt
counts). Measures first-attempt / recovery / terminal hold rates per
segment, failure reasons, time-to-ingestion, latency and model calls;
verifies the privacy sentinel (no source-fixture third-party name
survives into stored text), the replay-v1 exact outputs, the newsletter
exemption and history-sync markers; optionally runs the paired
cognitive-impact stage (original vs stored-pseudonymized analyzer
runs, held messages counted as blocked — `--no-cognitive-impact` to
skip, `--cognitive-impact-limit N` to cap).

```bash
set -a && . ./.env && set +a
.venv/bin/python scripts/replay_waha_production_shapes_live.py \
  --fixture tests/evaluation/results/waha_production_shape_replay_v1.json
.venv/bin/python scripts/replay_waha_production_shapes_live.py ... --live
```
