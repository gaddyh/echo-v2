# Engineering Procedures

Read this document before starting any non-trivial task: investigation,
planning, implementation, evaluation of AI behavior, dataset work, or
production investigation. AGENTS.md carries the condensed rules; this
document carries the full procedures.

## Investigation procedure

1. Reproduce or locate the concrete evidence first (failing test, log
   line, DB row, telemetry). Do not theorize before observing.
2. Read the relevant component documentation before re-deriving
   behavior from code (see the doc map in AGENTS.md).
3. Trace the code path end-to-end (route → service → persistence).
   Prefer reading the actual implementation over historical
   documentation when they might disagree — and if they disagree,
   investigate and report the discrepancy rather than silently choosing
   one.
4. When debugging, add targeted logging or a failing test that
   reproduces the issue; identify the root cause before attempting
   fixes; verify the fix addresses the root cause, not the symptom.
5. Prefer the narrowest relevant test file when verifying behavior
   locally; run the full suite before a PR.

## Planning procedure

1. State the objective and the expected user-visible outcome.
2. Identify affected components and their documentation (see the doc
   map in AGENTS.md).
3. For changes affecting AI behavior, follow the evaluation engineering
   procedure below — acceptance criteria are defined BEFORE
   implementation.
4. Identify database implications (new migration? backfill? deployed
   migration ordering), feature flags (default-off?), and rollout/
   rollback considerations.
5. Choose the smallest change that satisfies the objective.
6. For ambiguous requests: first attempt interpretation from context
   and the codebase; ask a focused clarifying question only when
   genuinely blocked.

## Implementation procedure

- Follow existing codebase conventions: read neighboring code, use
  existing utilities and ports/adapters patterns, do not add
  dependencies without checking they are already used (and prefer
  versions published ≥7 days ago).
- Keep ruff-format clean on changed files; write compact, idiomatic
  code; do not add or remove comments unless asked.
- Every behavior change needs a test (prefer a failing test first for
  bug fixes).
- Keep prompts and serialized payload field order stable where prompt
  caching depends on them (see `docs/operations/ai-costs.md`).
- New feature flags default to `false` unless explicitly decided
  otherwise; zero behavior change when off.
- Do not modify repository security policies, compliance controls, or
  exposure of secrets. Never commit credentials.

## Evaluation engineering procedure (changes affecting AI behavior)

Mandatory sequence:

1. **Hypothesis** — define the hypothesis and the expected improvement
   in one or two sentences.
2. **Components & datasets** — identify affected components (Security/
   Exposure analyzers, judges, incident matcher, WFM analyzer) and the
   evaluation datasets that exercise them.
3. **Baseline** — establish a reproducible baseline before implementing:
   pin the dataset version (`GUARD_EVAL_SOURCE=langsmith
   GUARD_EVAL_DATASET_VERSION=...` or the local canonical Gold), record
   model/settings/commit.
4. **Acceptance criteria** — define, before implementing, what result
   counts as success (e.g. "no FN increase on Security; Exposure FN
   decrease; no new FP"), and what counts as regression.
5. **Smallest change** — implement the minimal relevant change.
6. **Comparable runs** — run baseline and candidate under identical
   conditions: same dataset version, model, provider settings,
   reasoning effort, concurrency; `LANGSMITH_TRACING=false`.
7. **Repetitions** — use 3–5 repetitions where stochastic variation
   matters (single runs are indicative only; the recorded full-dataset
   baseline was 1× and awaits 3× confirmation before promotion).
8. **Compare** — precision, recall, TP/FP/FN/TN, per-scenario
   (per-case/per-checkpoint) results, and failure stability
   (operational/evidence failures vs verdict mismatches). Ambiguous and
   uncertain labels are excluded from binary denominators — do not
   manufacture certainty.
9. **Judges independently** — when judges are affected, evaluate the
   affected judge suite(s) separately (`eval_security_judge` /
   `eval_exposure_judge`), not only end-to-end.
10. **Report before merging** — report regressions, limitations and
    unresolved issues in the PR; promotion of a new baseline is an
    explicit human decision.

Rules:

- Preserve the distinction between development (`dev`) and held-out
  (`holdout`) dataset splits. **Do not tune against holdout examples.**
- **Never change expected outcomes in Gold merely to make an evaluation
  pass** — Gold changes are deliberate human decisions with provenance.
- Do not conflate model errors, judge errors, annotation errors and
  infrastructure failures — classify each failure before counting it.
- Do not claim offline evaluation pass rates represent production
  accuracy.
- When changing an assessment contract (labels, schema), separately
  account for behavioral changes and labeling-contract changes.
- Canonical Gold authority is split (see Dataset management): the
  version-controlled source of record is
  `tests/evaluation/guard/gold/canonical_v1.json`; the LangSmith
  datasets are its synchronized projection and the live editing
  surface. Derived datasets must be generated through the approved
  mechanisms (`scripts/sync_guard_datasets.py`,
  `scripts/export_guard_feedback_candidates.py`) — never hand-edit
  remote examples to diverge from the review flow.

### Current evaluation limitations (explicitly accepted, not silently "fixed")

- Canonical Gold currently contains **only `dev`-split cases** — there
  are no held-out examples yet, so the dev/holdout discipline above is
  prospective.
- Challenge datasets (e.g. `security_challenge_gold.json`,
  `guard_long_day_sanity.json`) are ad-hoc, untracked local files used
  by the cache-experiment scripts; they are **not integrated** into the
  standard evaluation harness.
- Offline regression results are not estimates of production accuracy.
- Analyzer–judge agreement is not human ground truth (judges are
  themselves models under evaluation); the stratified
  PPI-equivalent estimator (`GuardQualityEstimationService`) estimates
  production quality against blind human labels — its assumptions are
  documented with its results and its populations never generalize
  beyond the eligible sampled population.

## Dataset management

- Canonical Gold: `tests/evaluation/guard/gold/canonical_v1.json`
  (schema + validation in `src/echo_v2/evals/canonical.py`; offline
  contract tests run in the normal suite). Legacy conversations
  awaiting review live in
  `tests/evaluation/guard/gold/candidates_v1.json` (never scored).
  Old→new mapping: `tests/evaluation/guard/gold/migration_map_v1.json`.
- Authority and reconciliation (since the 2026-12-03 migration): the
  version-controlled source of record is `canonical_v1.json` —
  reviewed in git, used by local runs, and what sync pushes; the
  LangSmith datasets are its synchronized projection and the live
  editing surface (edits take effect immediately for
  `GUARD_EVAL_SOURCE=langsmith` runs). Humans edit expectations in
  LangSmith; every LangSmith edit must be folded back into
  `canonical_v1.json` in a PR so the reviewed record, the local
  fallback and the frozen backups stay consistent.
  `human_reviewed: true` remote metadata protects an edited example
  from being overwritten by sync — sync reports the divergence as a
  conflict instead; a conflict means the two sides disagree and is
  resolved deliberately (decide the correct expectation, apply it to
  both sides), never by silently picking one. Full editing procedure:
  `tests/evaluation/guard/README.md` "Editing Gold examples directly
  in LangSmith".
- Sync only via `scripts/sync_guard_datasets.py` (dry-run default;
  `--apply` requires approval; never deletes; never overwrites
  `human_reviewed`; skips `real_pseudonymized` unless
  `--allow-real-conversations`).
- `tests/evaluation/guard/guard_peer_safety_raw_he.json` contains
  pseudonymized real minor conversations — keep it untracked and do not
  upload it anywhere without explicit authorization. It is not
  referenced by code.
- Local eval results are written under the git-ignored
  `tests/evaluation/results/` directory.

## Production investigation policy

- Production investigations are **read-only by default**.
- Wherever a database tool is used against production, use explicit
  read-only transactions (e.g. `psql` with
  `BEGIN; SET TRANSACTION READ ONLY; ... COMMIT;` or equivalent
  `default_transaction_read_only` where available). Read-only scripts
  like `scripts/connection_health_report.py` are preferred first.
- Require evidence before conclusions. Classify every statement as one
  of: **verified fact** (observed in telemetry/DB/logs), **hypothesis**
  (consistent but unproven), **estimate** (derived/assumption-based),
  **unknown** (no data). State which one you are making.
- For quantitative findings, document the time window, population,
  denominator, filters, and the relevant component/model/price
  versions. Distinguish missing telemetry (NULL / N/A) from
  zero-valued telemetry, and list-price estimates from actual provider
  billing.
- Never expose credentials, raw minor conversations, pairing QR
  images, or unnecessary personal information in logs, reports or PR
  descriptions. Do not reproduce personal identifiers in
  documentation.
- **Explicit approval is required before**: destructive operations,
  production data modifications, feature-flag changes, deployments, or
  any external data upload not covered by an approved procedure.
- Never execute a production-mutating script merely to verify its CLI
  interface — verify by reading source.
- Script safety classes (per script, in `docs/cli-reference.md`): local
  read-only / local mutation / production read-only / production
  mutation / external API costs / external data upload / user-visible
  side effects. Scripts with hardcoded production targets or real
  recipient identifiers are called out there explicitly.

## Database & migration safety

- Migrations live in `src/echo_v2/persistence/alembic/versions/`
  (naming `NNNN_snake_case`). Note: revision IDs do not always equal
  filenames (e.g. file `0027_guardian_name_onboarding.py` carries
  revision `0053_guardian_name_onboarding`); reason about order via
  revision strings, not filenames.
- Alembic reads `DATABASE_URL` from the environment at runtime
(`alembic.ini`'s URL is a local default only).
- Local development database: `docker compose up -d db` (Postgres 16,
  `echo:echo@localhost:5432/echo`). Persistence tests use
  testcontainers and need only a running Docker daemon.
- New migrations: write both `upgrade()` and `downgrade()`, add the
  matching Postgres integration test under `tests/persistence/`, and
  run the persistence group (`AGENTS.md` → Verification commands).
- Never run migrations against production without explicit approval.
  Deployed migrations must be backward-compatible with the running app
  version (additive columns nullable; no destructive renames in one
  step).
- ORM models are mapping convenience; Alembic migrations are the source
  of truth for production schema.

## Documentation maintenance

Update the affected documentation **in the same PR** whenever you
change:

- CLI interfaces (also `docs/cli-reference.md`),
- environment variables (also `.env.example`),
- assessment contracts / evaluation procedures (also
  `tests/evaluation/guard/README.md`),
- architectural invariants (the relevant `docs/architecture/*.md`),
- operational procedures (the relevant `docs/operations/*.md`),
- privacy or security behavior (also `docs/privacy-launch-readiness.md`
  and the policy-versioning procedure in
  `docs/architecture/guard.md`).

Keep transient investigation results and historical implementation
details out of the root AGENTS.md unless they establish an ongoing
engineering constraint. Clearly distinguish implemented from planned
functionality. Do not promote historical observations, measured
performance numbers or pilot assumptions into permanent architectural
guarantees — record measurements in dated docs (e.g.
`tests/evaluation/guard/BASELINE.md`) with their context.

## Planned work (NOT implemented)

The following are planned changes. Do not document or treat them as
existing behavior:

- Pseudonymization Phase 2E (production cutover of the stable-mode
  ingestion path): NOT implemented and NOT approved — the implemented
  Phase 2D verification
  (`tests/evaluation/pseudonymization/PHASE_2D_REPORT_2026-12-23.md`)
  concluded CONDITIONAL GO pending the owner's explicit sign-off on
  its findings and recommended configuration (see
  `docs/architecture/whatsapp-ingestion.md` → "Pseudonymization
  Phase 2D — verification" for the verification components).
  Implemented and default-off building
  blocks: Phase 1 (`GUARD_IDENTITY_MODE=stable_pseudonymized` pipeline
  passthrough with P-contract validation), Phase 2A (the persistent
  participant identity registry — `services/guard_identity_registry.py`,
  `persistence/postgres_guard_identity.py`, migrations `0089`/`0090`,
  `GUARD_IDENTITY_HMAC_SECRET`), Phase 2B (the identity-pseudonymization
  service — `services/guard_pseudonymization.py`, migration `0091`,
  `GUARD_PSEUDONYMIZATION_*`), Phase 2C (the stable-mode WAHA
  ingestion wiring before the first durable database write:
  `services/waha_stable_ingestion.py`, the sanitized inbox contract
  with `content_sha256`, the `waha_ingestion_failures` records with
  migration `0092`, the media-derived-text pseudonymization boundary
  and fail-closed startup validation — see
  `docs/architecture/whatsapp-ingestion.md` → "WAHA
  stable-pseudonymized ingestion (Phase 2C)"), and the Phase 2E
  compatibility step (the stable-mode Baileys ingestion wiring inside
  the existing `BaileysMessageConsumer` claim/ledger path, with
  claim-lease renewal during model calls and the same identity
  semantics as WAHA — `services/baileys_stable_ingestion.py`; legacy
  mode constructs none of it — see
  `docs/architecture/whatsapp-ingestion.md` → "Baileys
  stable-pseudonymized ingestion (Phase 2E compatibility)"), plus
  the Phase 2D verification and Phase 2E preconditions suites
  (`tests/evaluation/pseudonymization/PHASE_2E_PRECONDITIONS_REPORT_2026-12-24.md`).
- (the PPI estimator and the unified feedback-candidate lifecycle
  are implemented; see `docs/architecture/guard.md` → "Guard production
  quality estimation" and "Guard feedback loops".)

## Recently completed behavior changes

- **Guard analyzer completion-token cap raise** (implemented;
  reasoning-model Security and Exposure analyzers) —
  `max_completion_tokens` raised from `1200` to `4096`, now defined
  once as `guard_analyzer_budgets.REASONING_MAX_COMPLETION_TOKENS`
  and shared by both analyzers, their tests, and the cache-structure
  benchmark. Reasoning tokens consume the completion budget, so
  deep-deliberation calls on long windows could exhaust the old cap
  and fail with a truncated structured output instead of a decision
  (measured frequency:
  `tests/evaluation/guard/IDENTITY_EVALUATION_2026-12-13.md`).
  The cap only binds on exhaustion, so typical calls are unaffected;
  non-reasoning caps are unchanged.
- **Previous-day assessment removal** (implemented; security prompt
  `baseline-b-v7-current-day`) — Guard analyzer inputs are now the
  current local calendar day only. The processor no longer retrieves
  prior unresolved/uncertain assessments, `first_detected_at` always
  stamps the current detection, the `unresolved_prior_concern` payload
  block and its prompt sentences are gone, and the
  `latest_unresolved` repository method was removed. The
  `diagnostics.semantic_uncertainty` flag is no longer written (legacy
  rows only; Ops Center reads it for historical tri-state-era
  reconciliation). Reconstructed parent-feedback review contexts for
  legacy assessments that saw a prior concern are marked `incomplete`
  (`reconstructed_prior_context_dropped`), never `verified`/`exact`.
