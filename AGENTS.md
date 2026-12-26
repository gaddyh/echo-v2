# Echo v2 — Engineering Operating Manual

## Echo Guard cross-repository directory

These repositories belong to the same product ecosystem but have distinct
owners of behavior. The GitHub repositories below are the canonical locations;
the checkout names are suggestions for sibling directories in a shared
development workspace, not guaranteed local paths.

| Repository / checkout name | Canonical GitHub location | Owns / read first |
|---|---|---|
| `echo-v2` | https://github.com/gaddyh/echo-v2 | Production application: ingestion, identity registry and persistence, analyzer orchestration, alert policy, product UI, Ops Center and deployment configuration. Read `AGENTS.md`, `docs/architecture/whatsapp-ingestion.md` and `docs/architecture/guard.md` as relevant. |
| `guardmyteen_ai` | https://github.com/gaddyh/guardmyteen_ai | Standalone AI runtime: cognitive and newsletter analysis, pseudonymization model contracts, prompts, Gold cases and EDD. Read `AGENTS.md` and `docs/behavioral-contract.md`; Echo owns production orchestration and dependency pins. |
| `upcloud-waha-lab` | https://github.com/gaddyh/upcloud-waha-lab | WAHA/GOWS transport, UpCloud worker provisioning, batch agent, session management, ACK/retry/parked-message recovery and transport experiments. Read `AGENTS.md` and `exp/ECHO_API.md`. Access requires repository authorization. |
| `echo-whatsapp-connector` | https://github.com/gaddyh/echo-whatsapp-connector | Baileys transport, linked-device auth, connection lifecycle and provider event normalization. Read `AGENTS.md` and `README.md`. |
| `echo-guard-lab-v2` | https://github.com/gaddyh/echo-guard-lab-v2 | Independent synthetic EDD scenario generation, reviewed labels, distribution and provenance; not production orchestration. Read `AGENTS.md` and `README.md`. |

### Mandatory systemic-gap review (EDD)

Whenever a bug, missing capability, or new mechanism is discovered,
investigate whether it represents a broader systemic gap **before
implementing a fix, and again during code review**.

- Trace the underlying behavior end to end across relevant chat types,
  providers, event types, processing paths, analyzers, and related
  repositories. Check actual code, contracts, and tests; do not assume
  unaffected paths are safe merely because the original incident did not
  involve them.
- Identify existing shared mechanisms and prefer a common architectural
  solution over an incident-specific patch when the semantics are shared.
  Preserve intentional differences, repository ownership, and product
  policy; do not generalize blindly or expand scope without evidence.
- Check downstream consequences for privacy, identity, persistence,
  ordering, idempotency, concurrency, retries, analysis scheduling, and
  deployment compatibility wherever relevant.
- Document which paths are affected, unaffected (with evidence), or still
  unverified, and why any narrower scope is intentional. Add regression
  tests and, for AI behavior changes, EDD evaluations covering the
  relevant variants. Flag remaining cross-repository work explicitly.

### Working across repositories

- First look for sibling checkouts (for example, `../echo-v2`); verify the
  checkout's Git remote and current revision. If absent, use the canonical
  GitHub URL for authorized read access or cloning. Do not assume a fixed
  machine-specific path, credentials, branch, or deployed revision.
- Read the target repository's own `AGENTS.md` and relevant contracts before
  investigating or editing it. Its local instructions govern work there.
- Trace cross-service failures end to end: transport/wire behavior in the
  appropriate connector, ingestion and identity/persistence in Echo, and
  AI behavior in GuardMyTeen AI. Do not patch the wrong layer to mask an error.
- Verify both sides of any shared contract against actual code and tests.
  Coordinate separate PRs with explicit dependencies, compatibility,
  integration tests, rollout order and rollback instructions where needed.
- Verify the actual pinned revision and deployed version before drawing
  production conclusions. A change in a dependency repository does not
  automatically update Echo. Do not change pins, deploy, replay parked rows
  or alter production data without the required authorization.
- Never copy credentials, session keys, raw child messages or other sensitive
  data between repositories. Use synthetic fixtures and redacted evidence.
- Keep this directory synchronized across these repositories when their
  canonical locations or responsibilities change.

This is the authoritative operating manual for the repository. It is
loaded for every session; the documents it references must be read on
demand per the map below. When this document conflicts with code,
investigate and report the discrepancy — do not silently pick one.

## Repository overview

Echo v2 is a WhatsApp-native product for parents: a 360dialog bot
channel, child-account monitoring through three ingestion paths
(Baileys connector, WAHA batch agents, legacy Green API), a Guard
subsystem (Security/Exposure analyzers, judges, incident tracking,
parent alerts, consent), Waiting-for-me analysis, morning digests, and
a waiting-list mini web app. Python 3.13 / FastAPI / PostgreSQL
(Alembic) / OpenAI-Gemini-Modal providers, deployed on Render.
Migrations: `src/echo_v2/persistence/alembic/versions/` (head
`0088_cognitive_candidates`; revision IDs ≠ filenames in places).

## Source-of-truth hierarchy

1. **Current implementation and configuration** — actual runtime
   behavior (code, deployed env). Wins for "what happens now".
2. **AGENTS.md** (this file) — mandatory engineering procedures and
   constraints.
3. **Canonical Gold** (`tests/evaluation/guard/gold/canonical_v1.json`)
   — approved expected evaluation behavior: the version-controlled
   source of record; the LangSmith datasets are its synchronized
   projection and live editing surface (reconciliation in Dataset
   management).
4. **Evaluation README**
   (`tests/evaluation/guard/README.md`) — authoritative evaluation
   CLI and configuration reference.
5. **Architecture documentation** (`docs/architecture/*.md`) —
   subsystem design and invariants.
6. **Historical documents** (roadmaps, BASELINE.md, PR descriptions) —
   context only; never quote as current guarantees.

## Mandatory document map — read before working on…

| Task / subsystem | Must read first |
|---|---|
| Any non-trivial task (investigate/plan/implement) | `docs/engineering-procedures.md` |
| Any CLI usage beyond the commands in this file | `docs/cli-reference.md` |
| Guard analyzers, judges, Incident Tracker, consent, feedback review | `docs/architecture/guard.md` + `tests/evaluation/guard/README.md` |
| Changing AI behavior (prompts, models, assessment contracts) | `docs/engineering-procedures.md` → Evaluation engineering procedure |
| Message ingestion, Baileys connector contract, WAHA (any phase) | `docs/architecture/whatsapp-ingestion.md` |
| Media enrichment, Gemini video, video/YouTube links, SSRF guard | `docs/architecture/media-enrichment.md` |
| AI usage ledger, pricing, prompt-cache telemetry, Modal costs | `docs/operations/ai-costs.md` |
| Ops Center, admin dashboards, ops digests | `docs/operations/ops-center.md` |
| Production investigation (any) | `docs/engineering-procedures.md` → Production investigation policy |
| Datasets, Gold editing, LangSmith sync | `tests/evaluation/guard/README.md` |
| Privacy policy, retention, consent compliance | `docs/privacy-launch-readiness.md` |
| Guard product taxonomy/decision spec | `GUARD_ANALYSIS_AND_EVALUATION.md` |
| Connector incidents (disconnects, pairing) | `BAILEYS_INCIDENT_COOKBOOK.md` |
| WAHA agent protocol (external lab repo) | `docs/upcloud-waha-agent-prompt.md`, `docs/waha-agent-account-identity.md` |
| Legacy/pending product plans | `ECHO_GUARD_ROADMAP.md` (historical) |

## Mandatory engineering principles

- Evidence before conclusions; root cause before fix; failing test
  first for bugs. Classify claims as verified fact / hypothesis /
  estimate / unknown.
- Smallest relevant change; existing conventions and patterns; no new
  dependencies unless already vetted and ≥7 days published.
- Every behavior change ships with a test; feature flags default to
  `false` with zero behavior change when off.
- Prompt-prefix stability is a production cost constraint — do not
  reorder serialized analyzer/judge payload fields casually
  (`docs/operations/ai-costs.md`).
- Production is read-only by default and mutations require explicit
  approval (below).
- Distinguish implemented from planned functionality. Implemented: the
  stratified representative human-review sampling, the stratified
  PPI-equivalent quality estimator (`GuardQualityEstimationService` —
  computed on read, rendered in Guard Overview "How accurate are we?"),
  and the unified two-source regression-candidate lifecycle
  (`docs/architecture/guard.md` → Guard production quality estimation /
  Guard feedback loops). Semantic-null
  removal is implemented (binary analyzer LLM contracts), as is the
  previous-day assessment context removal (current-day-only analyzer
  inputs, `baseline-b-v7-current-day`). The Universal Analyzer arm
  (`GUARD_ANALYSIS_MODE=universal`, frozen
  `universal-intent-general-he-v2` plus the group-chat
  `universal-intent-general-he-v2-exposure-threshold` variant, default
  `legacy` with byte-identical legacy behavior) is implemented; no
  production cutover has occurred. The Cognitive Analyzer arm
  (`GUARD_ANALYSIS_MODE=cognitive_shadow` / `cognitive`, the pinned
  `guardmyteen_ai` package runtime behind the Universal processor —
  see `docs/architecture/guard.md` → Cognitive Analyzer) is implemented
  and default-off; valid-but-unresolved cognitive outcomes
  (`requires_review`) persist as semantic-uncertainty nulls for human
  review (never negatives, no automatic retry), technical cognitive
  failures retry with backoff, and it is not activated in production
  pending explicit cutover approval. Pseudonymization Phase 2A (the
  persistent participant identity registry, default off, standalone)
  and Phase 2B (the standalone identity-pseudonymization service and
  durable external-entity registry on the pinned runtime —
  `GUARD_PSEUDONYMIZATION_MODEL` unset by default: zero AI calls in
  legacy operation; nothing in the production pipeline constructs it)
  are implemented. Phase 2C (the stable-mode WAHA ingestion wiring
  before the first durable database write —
  `services/waha_stable_ingestion.py`, the sanitized inbox contract,
  `waha_ingestion_failures` with migration `0092`, the
  media-derived-text pseudonymization boundary and fail-closed startup
  validation under `GUARD_IDENTITY_MODE=stable_pseudonymized`; the
  legacy default keeps byte-identical ingestion with zero AI calls) is
  implemented and default-off. The Phase 2E compatibility step
  (stable-mode Baileys ingestion inside the existing
  `BaileysMessageConsumer` claim/ledger path —
  `services/baileys_stable_ingestion.py`, claim-lease renewal during
  model calls, the same identity semantics as WAHA; legacy constructs
  none of it) is implemented and default-off. Phase 2D (the comprehensive
  verification: identity-quality suites on the unified P namespace,
  the live production-shaped WAHA replay, the paired Cognitive
  Analyzer regression, load/failure-injection runs and the
  consolidated report —
  `tests/evaluation/pseudonymization/PHASE_2D_REPORT_2026-12-23.md`)
  is implemented: CONDITIONAL GO, pending the owner's explicit
  sign-off before the Phase 2E production cutover (not implemented,
  not approved; nothing activates stable mode automatically). The
  Newsletter Guard V2 arm (`GUARD_NEWSLETTER_ANALYZER_V2_ENABLED`,
  default off; per-post decisions through the finalized GuardMyTeen
  Newsletter V2 runtime pinned at `f7b1019` (v0.3.2, layered on the
  merged integration pin incl. the immutable-context-anchor fix), safe link inspection via
  the shared SSRF-safe fetcher with DNS-rebinding IP pinning, the
  privacy-safe cross-child shared link cache, per-post retry
  orchestration with the five operational states, and window-level
  notification aggregation through the existing Incident Tracker —
  see `docs/architecture/guard.md` → Newsletter Guard V2) is
  implemented and NOT activated in production pending integration
  testing and explicit owner approval. Independent worker/session/
  delivery health monitoring (the agent 1.1 heartbeat contract — the
  worker `health` field is the worker dimension only, never derived
  from Echo batch POST outcomes; the `delivery` object persisted as
  `waha_workers.delivery` JSONB with migration `0097`, consumed by the
  Ops Center `waha_delivery` section and per-user delivery fields with
  terminal/retrying/degraded/recovered/unknown classification; manual
  linking via `scripts/link_waha_session.py` records the
  `waha_sessions` assignment with normal-provisioning invariants —
  see `docs/architecture/whatsapp-ingestion.md` and
  `docs/operations/ops-center.md`; contract in the upcloud-waha-lab
  repository, `exp/ECHO_API.md`) is implemented and backward
  compatible with pre-1.1 agents (missing telemetry renders as
  explicitly unknown, never healthy or zero).
- Full procedures: `docs/engineering-procedures.md`
  (investigation, planning, implementation, evaluation, datasets,
  production investigation, database safety, documentation
  maintenance).

## Verification commands

- **Tests**: `.venv/bin/python -m pytest` (asyncio mode `auto` — no
  async markers needed; persistence tests need a running Docker daemon
  via Testcontainers)
- **Coverage gate**: `.venv/bin/python -m pytest --cov --cov-report=term-missing --cov-fail-under=95`
- **Lint**: `.venv/bin/ruff check src tests`
- **Format**: `.venv/bin/ruff format src tests` (keep changed files
  fully ruff-format clean; `--check` verifies without writing)
- **Type check**: `.venv/bin/mypy` (strict, configured in
  `pyproject.toml`)

### Test selection guidance

- Do not run the entire suite for every local edit — prefer the
  narrowest relevant test file.
- Guard unit tests: `.venv/bin/python -m pytest 'tests/**/test_guard*.py' -q`
- Guard review/persistence changes: include
  `tests/services/test_guard_review_service.py`,
  `tests/persistence/test_postgres_guard.py`,
  `tests/persistence/test_postgres_guard_review.py` (Postgres
  Testcontainer + migrations).
- Real media E2E (`tests/services/test_media_e2e.py`) calls OpenAI/
  Modal/external HTTP when credentials exist — exclude from routine
  runs: `.venv/bin/python -m pytest --ignore=tests/services/test_media_e2e.py -q`
- Slow tests: `.venv/bin/python -m pytest --durations=30`.
- Full suite before a PR. CI runs the full suite on Python 3.13.
- Ordinary pytest runs never make external API calls — all `eval_*`
  markers are deselected by default.

### Frequent auxiliary commands

- Local DB: `docker compose up -d db`; migrations:
  `.venv/bin/alembic upgrade head`.
- Evaluation and every other CLI: `docs/cli-reference.md` (Guard
  evaluation: `tests/evaluation/guard/README.md` is authoritative).

## Evaluation engineering (changes affecting AI behavior)

Mandatory policy — full procedure and current limitations in
`docs/engineering-procedures.md`. Condensed:

1. Define hypothesis + expected improvement. 2. Identify affected
components + datasets. 3. Establish a reproducible baseline (pinned
dataset version, model, commit). 4. Define acceptance criteria BEFORE
implementing. 5. Smallest relevant change. 6. Run baseline and
candidate under identical conditions (`LANGSMITH_TRACING=false`). 7.
Use 3–5 repetitions for stochastic variation. 8. Compare precision,
recall, FP/FN, per-scenario results, failure stability. 9. Evaluate
affected judges independently. 10. Report regressions/limitations in
the PR before merging.

- Never tune against holdout examples; never change Gold expectations
  to make an evaluation pass; never conflate model, judge, annotation
  and infrastructure failures.
- Offline pass rates are NOT production accuracy; analyzer–judge
  agreement is NOT human ground truth.
- Canonical Gold's version-controlled file is the record of approved
  expectations and LangSmith is the editable projection (see Dataset
  management); derived datasets only via approved mechanisms
  (`scripts/sync_guard_datasets.py`,
  `scripts/export_guard_feedback_candidates.py`).
- Current limitation: Gold has only `dev`-split cases (no holdout yet);
  challenge datasets are not integrated into the standard harness.

## Dataset management

- Canonical Gold: `tests/evaluation/guard/gold/canonical_v1.json`
  (validation: `src/echo_v2/evals/canonical.py` + offline contract
  tests). Unreviewed legacy:
  `tests/evaluation/guard/gold/candidates_v1.json` (never scored).
  Mapping: `tests/evaluation/guard/gold/migration_map_v1.json`.
- Authority: `canonical_v1.json` is the version-controlled source of
  record; the LangSmith datasets are its synchronized projection and
  the live editing surface. Humans edit expectations in LangSmith;
  every edit is folded back into `canonical_v1.json` in a PR; sync
  reports `human_reviewed` divergence as a conflict — resolve
  deliberately, never by silently picking a side.
- LangSmith sync: `scripts/sync_guard_datasets.py` — dry-run default;
  `--apply` mutates remote datasets and requires approval; never
  deletes; never overwrites `human_reviewed`; skips
  `real_pseudonymized` unless `--allow-real-conversations`.
- `tests/evaluation/guard/guard_peer_safety_raw_he.json` contains
  pseudonymized real minor conversations — keep untracked; never
  upload without explicit authorization.
- Details (editing Gold in LangSmith, frozen exports, splits):
  `tests/evaluation/guard/README.md`.

## Production investigation

- Read-only by default; explicit read-only transactions against the
  production DB (`BEGIN; SET TRANSACTION READ ONLY;`), or use the
  read-only scripts in `docs/cli-reference.md`.
- Classify findings (verified fact / hypothesis / estimate / unknown);
  for quantitative findings state time window, population,
  denominator, filters, component/model/price versions.
- Missing telemetry (NULL/N/A) ≠ zero telemetry. List-price estimates ≠
  provider billing.
- Never expose credentials, raw minor conversations, pairing QR
  images, or unnecessary personal data in logs, reports or PRs.
- Explicit approval BEFORE: destructive operations, production data
  modifications, feature-flag changes, deployments, external data
  uploads. Never run a production-mutating script just to verify its
  interface.
- Full policy: `docs/engineering-procedures.md` → Production
  investigation policy.

## Database and migration safety

- Migrations under `src/echo_v2/persistence/alembic/versions/`;
  Alembic reads `DATABASE_URL` at runtime; revision IDs can differ
  from filenames. Write `upgrade()` + `downgrade()`, add a Postgres
  integration test, run the persistence group.
- Never run migrations against production without explicit approval;
  deployed migrations must be backward-compatible (additive,
  nullable).
- Full policy: `docs/engineering-procedures.md` → Database & migration
  safety.

## Privacy and security invariants

- Never log or persist pairing QR images; never log message content in
  operational telemetry; `pipeline_events` carries metadata, not
  conversation text.
- Privacy policy versioning procedure (archive → bump
  `PRIVACY_POLICY_VERSION`/`PRIVACY_POLICY_SHA256` in
  `services/guard_consent.py`; drift test enforces):
  `docs/architecture/guard.md`.
- SSRF guard: media/URL downloads validate destinations before
  connecting (HTTPS-only, private/loopback/metadata IPs rejected,
  redirects re-validated) — preserve this in any downloader change
  (`docs/architecture/media-enrichment.md`).
- Consent is transactional and challenge-bound; never authorize from
  "the latest pending enrollment" (`docs/architecture/guard.md`).
- Restricted-origin cases (`real_pseudonymized`) never leave local
  evaluation without explicit authorization.
- Data-flow/retention audit: `docs/privacy-launch-readiness.md`.

## Git and PR workflow

- Never push feature work directly to `main`. Branch from up-to-date
  main: `git switch main && git pull --ff-only origin main && git switch -c feature/<short-name>`
  (unique, meaningful names). Push and open a PR targeting `main`.
- `main` requires the CI check `Test (Python 3.13)`; Python 3.10 CI
  was dropped in Dec 2026 (production = Render/3.13; `langsmith>=0.16`
  needs ≥3.11). `requires-python` stays `>=3.10` deliberately — raising
  it activates py311 ruff rules code-wide; do that as its own PR.
- Solo development: no manual PR approval required.
- Auto-merge: `gh pr merge --auto --squash <PR_NUMBER>`. **CI passing is
  necessary but not sufficient**: do not enable auto-merge while
  required behavioral evaluations, acceptance criteria or human-review
  decisions remain outstanding. CI passing ≠ evaluation acceptance ≠
  authorization to merge.
- Every PR description includes: Objective; Scope; Implementation
  summary; Verification commands and results; Evaluation results (when
  applicable); Database and deployment implications; Risks and known
  limitations; Documentation changes.

## Documentation maintenance

Update affected documentation in the SAME PR when changing: CLI
interfaces (`docs/cli-reference.md`), environment variables
(`.env.example`), assessment contracts / evaluation procedures
(`tests/evaluation/guard/README.md`), architectural invariants
(`docs/architecture/*.md`), operational procedures
(`docs/operations/*.md`), privacy or security behavior
(`docs/privacy-launch-readiness.md`).

Keep transient investigation results and historical details out of
this file unless they establish an ongoing constraint. Distinguish
implemented from planned functionality. Full policy:
`docs/engineering-procedures.md` → Documentation maintenance.

## Mandatory root-cause investigation before suppression (EDD)

**Never suppress unexplained data.** Before filtering, ignoring, dropping,
or classifying an unexpected input as contentless, investigate its
original payload and trace it across the entire processing pipeline.
Suppression must be evidence-based, never a workaround for an unsupported
format or an unexplained processing failure.

- Verify what the upstream provider actually emitted (event type,
  envelope, content fields, and relevant metadata), then compare each
  normalization, pseudonymization, persistence, enrichment, and analysis
  boundary. Distinguish genuinely content-free protocol traffic from
  content that was lost, unsupported, or not yet retrieved.
- Investigate representative examples and quantify affected and
  unaffected cases. Do not treat an `OTHER` type, null/empty text, a
  missing field, or a downstream error as proof that there is no relevant
  content. Check edits, replies, structured messages, media, and
  provider-specific formats wherever applicable, including other
  providers and chat types that share the mechanism.
- Document the root cause, evidence, scope, expected treatment, and any
  unresolved cases. If a format is unknown or a stage failed, distinguish
  that explicitly from a verified contentless event or successful
  no-alert outcome. Preserve existing durable retry/diagnostic paths;
  do not silently discard potentially relevant information.
- Fix information loss in the responsible layer and add regression
  coverage (and EDD evaluations when AI behavior is affected). Verify
  both that legitimate content reaches the consumer and that confirmed
  irrelevant protocol traffic does not produce duplicate analyses or
  spurious alerts. A decrease in error counts alone is not evidence of
  correctness.
- Investigate production read-only by default, using redacted metadata,
  authorized evidence, and synthetic fixtures. Never commit raw child
  messages, secrets, or personal data, or change production filtering,
  retention, replay, or deployment behavior without the required
  authorization. Existing evidence-backed suppression policies remain
  valid; re-open them if new evidence contradicts their assumptions.
