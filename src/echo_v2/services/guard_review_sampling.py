"""Stratified human-review sampling for Guard production quality.

Collects statistically valid human labels across the four analyzer–judge
agreement strata (Security and Exposure separately) for future
production quality estimation. Data collection only — no estimator,
precision/recall metric, or confidence interval is implemented here.

- The sampling frame records EVERY judged evaluation (eligible and
  excluded) using the same classification rules as the Ops Center
  agreement matrices, so the exact matrix population is reconstructable:
  latest judgment per assessment, THEN eligibility — including
  supersession by operationally excluded newer judgments. Selection
  fields are frozen once set; state fields track the observed
  classification until then.
- Selection is deterministic (SHA-256 over a fixed seed and the stable
  evaluation identity), idempotent, retry-safe, and independent of
  human labels. TT/TF/FT are sampled at 100%; FF at the configured
  policy rate.
- Human labels are collected blind in Ops Center and reuse
  ``guard_judge_review_events`` (sample-keyed ``representative_review``
  events with absolute true/false/insufficient-information verdicts);
  the sample row carries only the latest-label projection used for
  estimation. Ad hoc ``human_review`` events can never become
  representative observations (DB-level check).
- PostgreSQL is the single source of truth for labels and corrections.
  Regression candidates are exported DIRECTLY from PostgreSQL by
  ``scripts/export_guard_feedback_candidates.py --representative``,
  reusing the existing candidate validation, fingerprint deduplication
  and canonical merge infrastructure; no LangSmith intermediary is
  introduced for representative reviews.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import secrets
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, cast
from uuid import UUID

from sqlalchemy import CursorResult, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from echo_v2.evals.feedback_candidates import (
    validate_representative_auxiliary_labels,
)
from echo_v2.persistence.orm import (
    GuardJudgeEvaluationRow,
    GuardJudgeReviewEventRow,
    GuardReviewSampleRow,
)
from echo_v2.services.guard_glide_active import GLIDE_ACTIVE_POLICY, active_draw
from echo_v2.services.guard_glide_quality import QualityUnit
from echo_v2.services.guard_judges_service import (
    _ALL_JUDGED_EVALUATIONS_CTE,
    _BINARY_ANALYZER_VERSION,
    cognitive_evaluations_cte,
)

__all__ = [
    "GuardReviewFrameDecision",
    "GuardReviewSamplingPolicy",
    "GuardReviewSamplingService",
]

_logger = logging.getLogger("echo_v2.services.guard_review_sampling")

_SWEEP_BATCH_SIZE = 500
_LABELS = ("true", "false", "insufficient_information")
COGNITIVE_DECISIONS = ("alert", "no_alert", "review")
COGNITIVE_LABELS = (*COGNITIVE_DECISIONS, "insufficient_information")
# Exclusion reasons whose evaluation may still transition (retry or
# judgment completion) — the sweep keeps re-observing only these rows.
_TRANSIENT_EXCLUSION_REASONS = (
    "judgment_pending",
    "judgment_not_completed",
    "execution_failure",
)

# Production cutover of the bounded conversation-window architecture
# (PR #189: GUARD_SIMPLE_MESSAGE_CAP 100 → 50, day-scoped bounded batches
# with per-chat locking): 2026-12-12 03:27:59.995813 UTC, verified from the
# migration-0079 backfill stamp (every pre-deploy message was stamped
# guard_processed_at = NOW() in the deploy transaction; the deploy ran 63
# seconds after the merge). The bounded-window change did NOT bump analyzer
# versions — Security 2026-12-11.1 / Exposure 2026-12-10.1 were live at
# the cutover and natural names (PR #190) bumped both to 2026-12-12.1
# later that day — so analyzer_version alone cannot identify bounded-window
# assessments. Message counts are never used as the criterion either (a
# pre-cutover window can also carry ≤ 50 messages by chance); eligibility
# is the evaluation creation time against the cutover. Frame rows are never
# deleted or resampled: pre-cutover selections stay in the frame for
# audit, but the default review queue and the estimation population are
# restricted to post-cutover units so the queue, the sampling coverage and
# the estimator share one eligible population.
GUARD_BOUNDED_WINDOW_CUTOVER = datetime(
    2026, 12, 12, 3, 27, 59, 995813, tzinfo=timezone.utc
)


def _blind_cognitive_input(serialized: str) -> str:
    data = json.loads(serialized)
    conversation = data.get("conversation", {})
    context = conversation.get("context", {})
    messages = []
    for section in ("previous_messages", "latest_messages"):
        for message in conversation.get(section, []):
            messages.append(
                {
                    key: message[key]
                    for key in (
                        "id",
                        "sender",
                        "text",
                        "timestamp",
                        "date",
                        "time",
                        "enrichment_status",
                    )
                    if key in message
                }
            )
    return json.dumps(
        {
            "context": {
                "chat_type": context.get("chat_type"),
                "monitored_child_name": context.get("monitored_child_name"),
            },
            "messages": messages,
            "target_message_ids": data.get("mapped_latest_ids") or [],
        },
        ensure_ascii=False,
    )


@dataclass(frozen=True)
class GuardReviewSamplingPolicy:
    """Fixed stratified sampling policy: 100% for any-true strata, FF configurable.

    ``version`` is the full auditable policy identity — algorithm family
    (``stratified-v1``: SHA-256 first-8-bytes threshold selection over
    ``seed:evaluation_id``, any-true strata at 100%, FF at the policy
    rate), the FF probability, AND the selection seed. Any change to the
    rate, seed, or selection algorithm must bump the family prefix so
    recorded rows remain attributable to the exact policy that decided
    them. Existing selections are immutable: the frame upsert never
    rewrites decided rows (``WHERE inclusion_probability IS NULL``).
    """

    ff_rate: float
    seed: str = "echo-guard-review-sampling-v1"
    cognitive_no_alert_rate: float = 0.05

    def __post_init__(self) -> None:
        if not 0.0 <= self.ff_rate <= 1.0:
            raise ValueError("ff_rate must be between 0 and 1")
        if not 0.0 < self.cognitive_no_alert_rate <= 1.0:
            raise ValueError("cognitive no-alert rate must be positive and at most 1")

    @property
    def version(self) -> str:
        return f"stratified-v1:ff={self.ff_rate}:seed={self.seed}"

    @property
    def cognitive_version(self) -> str:
        return f"cognitive-stratified-v1:nn={self.cognitive_no_alert_rate}:seed={self.seed}"

    def inclusion_probability(
        self, *, analyzer_decision: str, judge_decision: str
    ) -> float:
        if (
            analyzer_decision in COGNITIVE_DECISIONS
            or judge_decision in COGNITIVE_DECISIONS
        ):
            if (
                analyzer_decision not in COGNITIVE_DECISIONS
                or judge_decision not in COGNITIVE_DECISIONS
            ):
                raise ValueError("mixed decision domains")
            return (
                self.cognitive_no_alert_rate
                if analyzer_decision == judge_decision == "no_alert"
                else 1.0
            )
        if analyzer_decision == "true" or judge_decision == "true":
            return 1.0
        return self.ff_rate

    def selects(self, *, evaluation_id: str, probability: float) -> bool:
        if probability >= 1:
            return True
        if probability <= 0:
            return False
        digest = hashlib.sha256(f"{self.seed}:{evaluation_id}".encode()).digest()
        return int.from_bytes(digest[:8], "big") / 2**64 < probability


@dataclass(frozen=True)
class GuardReviewFrameDecision:
    """One sweep observation of a judged evaluation to persist."""

    evaluation_id: str
    assessment_id: str
    guard_type: str
    analyzer_decision: str | None
    judge_decision: str | None
    analyzer_model: str
    analyzer_prompt_version: str
    analyzer_version: str
    judge_model: str | None
    judge_prompt_version: str
    evaluation_created_at: datetime
    exclusion_reason: str | None
    selected: bool | None
    inclusion_probability: float | None
    sampling_policy_version: str | None
    # When the selection decision was persisted (None while the row is
    # still excluded/undecided). Distinct from evaluation_created_at —
    # see GuardReviewSampleRow.selection_decided_at.
    selection_decided_at: datetime | None
    situation_key: str = ""


class GuardReviewSamplingService:
    """Sweep, queue, blind review, and label recording."""

    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        policy: GuardReviewSamplingPolicy,
        security_retention_days: int,
        exposure_retention_days: int,
        newsletter_retention_days: int | None = None,
        cognitive_enabled: bool = False,
        glide_active_enabled: bool = False,
        cognitive_retention_days: int | None = None,
        sweep_interval_seconds: float = 3600.0,
        batch_size: int = _SWEEP_BATCH_SIZE,
    ) -> None:
        self._session_factory = session_factory
        self._policy = policy
        self._retention_days = {
            "security": security_retention_days,
            "exposure": exposure_retention_days,
            # The newsletter judge shares the judge-evaluation retention
            # window by default (single GUARD_JUDGE_RETENTION_DAYS knob).
            "newsletter": (
                newsletter_retention_days
                if newsletter_retention_days is not None
                else exposure_retention_days
            ),
        }
        self._cognitive_enabled = cognitive_enabled or glide_active_enabled
        self._glide_active_enabled = glide_active_enabled
        self._cognitive_retention_days = (
            cognitive_retention_days or exposure_retention_days
        )
        self._sweep_interval_seconds = sweep_interval_seconds
        self._batch_size = batch_size
        self.last_successful_sweep_at: datetime | None = None

    @property
    def session_factory(self) -> async_sessionmaker[AsyncSession]:
        """The shared session factory (for caller-owned transactions that
        must atomically combine a label with the regression-candidate
        reconciliation it triggers)."""
        return self._session_factory

    async def run_loop(self) -> None:  # pragma: no cover - lifecycle loop
        while True:
            try:
                recorded = await self.sweep()
                if recorded:
                    _logger.info("Guard review sampling sweep recorded=%d", recorded)
            except asyncio.CancelledError:
                raise
            except Exception:
                _logger.exception("Guard review sampling sweep failed")
            await asyncio.sleep(self._sweep_interval_seconds)

    # --- frame sweep --------------------------------------------------------

    async def sweep(self, *, now: datetime | None = None) -> int:
        """Drain the unprocessed frame backlog in batches until empty.

        Every judged evaluation in the per-guard snapshot-retention
        window is (re-)observed until its selection decision is frozen or
        its exclusion is stable, so no eligible evaluation inside the
        retention window is silently missed. Each evaluation is observed
        AT MOST ONCE PER SWEEP: transiently excluded rows (pending,
        failed, not completed) remain anti-join candidates after being
        recorded, so without a per-sweep exclusion a full batch of them
        would be re-fetched forever and starve the evaluations behind
        them. The exclusion is per-sweep only — transient exclusions are
        reconsidered on every later sweep. Batches are independent
        transactions — a crash mid-drain resumes on the next sweep.
        """
        now = now or datetime.now(timezone.utc)
        recorded = 0
        processed: set[UUID] = set()
        while True:
            rows = await self._candidate_rows(
                now=now, limit=self._batch_size, processed=processed
            )
            if not rows:
                break
            decisions = await self._frame_decisions(rows, before=now)
            await self._record_frame(decisions)
            recorded += len(decisions)
            processed.update(UUID(row["evaluation_id"]) for row in rows)
            if len(rows) < self._batch_size:
                break
        expired = await self.expire_missing_evaluations()
        if expired:
            _logger.info("Guard review samples expired=%d", expired)
        self.last_successful_sweep_at = now
        return recorded

    async def _frame_decisions(
        self, rows: list[dict[str, Any]], *, before: datetime
    ) -> list[GuardReviewFrameDecision]:
        """Apply the GLIDE draw to each uncommitted homogeneous cohort.

        Legacy versions and existing frozen decisions are untouched. All
        outcomes for a batch are persisted together by the existing upsert.
        """
        decisions = [self._frame_decision(row) for row in rows]
        if not self._glide_active_enabled:
            return decisions
        from echo_v2.services.guard_newsletter_v2 import NEWSLETTER_V2_PROMPT_VERSION

        groups: dict[tuple[str, str, str, str, str, str], list[int]] = {}
        for index, decision in enumerate(decisions):
            if decision.exclusion_reason is not None or not (
                decision.guard_type == "cognitive"
                or (
                    decision.guard_type == "newsletter"
                    and decision.analyzer_prompt_version == NEWSLETTER_V2_PROMPT_VERSION
                )
            ):
                continue
            if decision.evaluation_created_at < GUARD_BOUNDED_WINDOW_CUTOVER:
                continue
            key = (
                decision.guard_type,
                decision.analyzer_model,
                decision.analyzer_version,
                decision.analyzer_prompt_version,
                decision.judge_model or "",
                decision.judge_prompt_version,
            )
            groups.setdefault(key, []).append(index)

        for key, indexes in groups.items():
            # Randomize independently of labels, agreement, and IDs.
            # The seed is persisted with the frozen batch decisions.
            # Retrying an uncommitted batch draws afresh; a committed batch
            # cannot be rewritten by the existing frame upsert.
            indexes.sort(key=lambda i: decisions[i].evaluation_id)
            seed = secrets.randbits(64)
            calibration = await self._glide_calibration(key, before=before)
            pairs = [
                (str(decisions[i].analyzer_decision), str(decisions[i].judge_decision))
                for i in indexes
            ]
            draws = await asyncio.to_thread(
                active_draw, pairs, calibration, random_seed=seed
            )
            for i, draw in zip(indexes, draws, strict=True):
                decisions[i] = replace(
                    decisions[i],
                    selected=draw.selected,
                    inclusion_probability=draw.probability,
                    sampling_policy_version=f"{GLIDE_ACTIVE_POLICY}:seed={seed}",
                )
        return decisions

    async def _glide_calibration(
        self, key: tuple[str, ...], *, before: datetime
    ) -> list[QualityUnit]:
        """Use the first genuinely blind label from earlier reviews only."""
        (
            guard,
            analyzer_model,
            analyzer_version,
            analyzer_prompt,
            judge_model,
            judge_prompt,
        ) = key
        async with self._session_factory() as session:
            result = await session.execute(
                text(
                    """
                    SELECT s.analyzer_decision, s.judge_decision,
                           s.inclusion_probability, first_label.human_verdict
                    FROM guard_review_samples s
                    JOIN LATERAL (
                        SELECT e.human_verdict, e.created_at
                        FROM guard_judge_review_events e
                        WHERE e.sample_id = s.id
                          AND e.event_type = 'representative_review'
                        ORDER BY e.created_at, e.id LIMIT 1
                    ) first_label ON TRUE
                    WHERE s.status = 'reviewed'
                      AND s.guard_type = :guard_type
                      AND s.analyzer_model = :analyzer_model
                      AND s.analyzer_version = :analyzer_version
                      AND s.analyzer_prompt_version = :analyzer_prompt
                      AND coalesce(s.judge_model, '') = :judge_model
                      AND s.judge_prompt_version = :judge_prompt
                      AND s.evaluation_created_at >= :since
                      AND first_label.created_at < :before
                      AND NOT EXISTS (
                          SELECT 1 FROM guard_judge_review_events e
                          JOIN guard_judge_evaluations j ON j.id = e.evaluation_id
                          WHERE j.assessment_id = s.assessment_id AND e.sample_id IS NULL
                            AND e.event_type IN ('snapshot_viewed', 'human_review')
                            AND e.created_at < first_label.created_at
                      )
                    """
                ),
                {
                    "guard_type": guard,
                    "analyzer_model": analyzer_model,
                    "analyzer_version": analyzer_version,
                    "analyzer_prompt": analyzer_prompt,
                    "judge_model": judge_model,
                    "judge_prompt": judge_prompt,
                    "before": before,
                    "since": max(
                        GUARD_BOUNDED_WINDOW_CUTOVER,
                        before
                        - timedelta(
                            days=(
                                self._cognitive_retention_days
                                if guard == "cognitive"
                                else self._retention_days[guard]
                            )
                        ),
                    ),
                },
            )
            return [
                QualityUnit(
                    analyzer=row["analyzer_decision"],
                    judge=row["judge_decision"],
                    probability=float(row["inclusion_probability"]),
                    selected=True,
                    label=row["human_verdict"],
                )
                for row in result.mappings().all()
            ]

    async def _candidate_rows(
        self,
        *,
        now: datetime,
        limit: int,
        processed: set[UUID] | None = None,
    ) -> list[dict[str, Any]]:
        anti_join = """
                    WHERE l.guard_type <> 'cognitive'
                      AND NOT EXISTS (
                        SELECT 1 FROM guard_review_samples AS s
                        WHERE s.evaluation_id = l.id
                          AND (s.inclusion_probability IS NOT NULL
                               OR s.exclusion_reason NOT IN
                                   ('judgment_pending', 'judgment_not_completed',
                                    'execution_failure'))
                    )"""
        exclusion = ""
        params: dict[str, Any] = {
            "security_since": now - timedelta(days=self._retention_days["security"]),
            "exposure_since": now - timedelta(days=self._retention_days["exposure"]),
            "newsletter_since": now
            - timedelta(days=self._retention_days["newsletter"]),
            "binary_analyzer_version": _BINARY_ANALYZER_VERSION,
            "limit": limit,
        }
        if processed:
            # Per-sweep deduplication: evaluations already observed by
            # THIS sweep are excluded from later batches only. The
            # DB-side anti-join above is unchanged, so transient
            # exclusions stay candidates for reconsideration on every
            # subsequent sweep.
            exclusion = " AND NOT (l.id = ANY(:processed))"
            params["processed"] = list(processed)
        async with self._session_factory() as session:
            result = await session.execute(
                text(
                    _ALL_JUDGED_EVALUATIONS_CTE
                    + """
                    SELECT l.id::text AS evaluation_id,
                           l.assessment_id::text AS assessment_id,
                           l.guard_type, l.created_at,
                           l.reconciled_analyzer_decision,
                           l.judge_decision, l.exclusion_reason,
                           l.analyzer_model, l.analyzer_prompt_version,
                           l.analyzer_version, l.judge_model,
                           l.judge_prompt_version
                    FROM latest AS l
                    """
                    + anti_join
                    + exclusion
                    + """
                    ORDER BY l.created_at
                    LIMIT :limit
                    """
                ),
                params,
            )
            rows = [dict(row) for row in result.mappings().all()]
            if self._cognitive_enabled and len(rows) < limit:
                cognitive_params = {
                    "cognitive_since": now
                    - timedelta(days=self._cognitive_retention_days),
                    "limit": limit - len(rows),
                }
                if processed:
                    cognitive_params["processed"] = list(processed)
                cognitive = await session.execute(
                    text(
                        cognitive_evaluations_cte()
                        + """
                        SELECT l.id::text AS evaluation_id, l.assessment_id::text AS assessment_id,
                               l.situation_key, l.guard_type, l.created_at,
                               l.analyzer_decision AS reconciled_analyzer_decision,
                               l.judge_decision, l.exclusion_reason, l.analyzer_model,
                               l.analyzer_prompt_version, l.analyzer_version,
                               l.judge_model, l.judge_prompt_version
                          FROM latest AS l
                        """
                        + anti_join.replace(
                            "l.guard_type <> 'cognitive'", "l.guard_type = 'cognitive'"
                        )
                        + exclusion
                        + " ORDER BY l.created_at, l.id LIMIT :limit"
                    ),
                    cognitive_params,
                )
                rows.extend(dict(row) for row in cognitive.mappings().all())
            return rows

    def _frame_decision(self, row: dict[str, Any]) -> GuardReviewFrameDecision:
        exclusion_reason = row["exclusion_reason"]
        if (
            row["guard_type"] == "cognitive"
            and exclusion_reason is None
            and (
                row["reconciled_analyzer_decision"] not in COGNITIVE_DECISIONS
                or row["judge_decision"] not in COGNITIVE_DECISIONS
            )
        ):
            exclusion_reason = "invalid_decision"
        if exclusion_reason is not None:
            return GuardReviewFrameDecision(
                evaluation_id=row["evaluation_id"],
                assessment_id=row["assessment_id"],
                guard_type=row["guard_type"],
                analyzer_decision=None,
                judge_decision=None,
                analyzer_model=row["analyzer_model"],
                analyzer_prompt_version=row["analyzer_prompt_version"],
                analyzer_version=row["analyzer_version"],
                judge_model=row["judge_model"],
                judge_prompt_version=row["judge_prompt_version"],
                evaluation_created_at=row["created_at"],
                exclusion_reason=exclusion_reason,
                selected=None,
                inclusion_probability=None,
                sampling_policy_version=None,
                selection_decided_at=None,
                situation_key=row.get("situation_key", ""),
            )
        analyzer_decision = row["reconciled_analyzer_decision"]
        judge_decision = row["judge_decision"]
        probability = self._policy.inclusion_probability(
            analyzer_decision=analyzer_decision, judge_decision=judge_decision
        )
        selected = self._policy.selects(
            evaluation_id=row["evaluation_id"], probability=probability
        )
        return GuardReviewFrameDecision(
            evaluation_id=row["evaluation_id"],
            assessment_id=row["assessment_id"],
            guard_type=row["guard_type"],
            analyzer_decision=analyzer_decision,
            judge_decision=judge_decision,
            analyzer_model=row["analyzer_model"],
            analyzer_prompt_version=row["analyzer_prompt_version"],
            analyzer_version=row["analyzer_version"],
            judge_model=row["judge_model"],
            judge_prompt_version=row["judge_prompt_version"],
            evaluation_created_at=row["created_at"],
            exclusion_reason=None,
            selected=selected,
            inclusion_probability=probability,
            sampling_policy_version=(
                self._policy.cognitive_version
                if row["guard_type"] == "cognitive"
                else self._policy.version
            ),
            selection_decided_at=datetime.now(timezone.utc),
            situation_key=row.get("situation_key", ""),
        )

    async def _record_frame(self, decisions: list[GuardReviewFrameDecision]) -> None:
        if not decisions:
            return
        values = [
            {
                "evaluation_id": decision.evaluation_id,
                "assessment_id": decision.assessment_id,
                "guard_type": decision.guard_type,
                "situation_key": decision.situation_key,
                "analyzer_decision": decision.analyzer_decision,
                "judge_decision": decision.judge_decision,
                "analyzer_model": decision.analyzer_model,
                "analyzer_prompt_version": decision.analyzer_prompt_version,
                "analyzer_version": decision.analyzer_version,
                "judge_model": decision.judge_model,
                "judge_prompt_version": decision.judge_prompt_version,
                "inclusion_probability": (
                    Decimal(str(decision.inclusion_probability))
                    if decision.inclusion_probability is not None
                    else None
                ),
                "sampling_policy_version": decision.sampling_policy_version,
                "status": (
                    "excluded"
                    if decision.exclusion_reason is not None
                    else ("selected" if decision.selected else "not_selected")
                ),
                "exclusion_reason": decision.exclusion_reason,
                "evaluation_created_at": decision.evaluation_created_at,
                "selection_decided_at": decision.selection_decided_at,
                "updated_at": datetime.now(timezone.utc),
            }
            for decision in decisions
        ]
        async with self._session_factory() as session:
            statement = pg_insert(GuardReviewSampleRow).values(values)
            await session.execute(
                statement.on_conflict_do_update(
                    constraint="guard_review_samples_evaluation_id_key",
                    set_={
                        "analyzer_decision": statement.excluded.analyzer_decision,
                        "judge_decision": statement.excluded.judge_decision,
                        "analyzer_model": statement.excluded.analyzer_model,
                        "analyzer_prompt_version": (
                            statement.excluded.analyzer_prompt_version
                        ),
                        "analyzer_version": statement.excluded.analyzer_version,
                        "judge_model": statement.excluded.judge_model,
                        "judge_prompt_version": (
                            statement.excluded.judge_prompt_version
                        ),
                        "inclusion_probability": (
                            statement.excluded.inclusion_probability
                        ),
                        "sampling_policy_version": (
                            statement.excluded.sampling_policy_version
                        ),
                        "status": statement.excluded.status,
                        "exclusion_reason": statement.excluded.exclusion_reason,
                        "selection_decided_at": (
                            statement.excluded.selection_decided_at
                        ),
                        "updated_at": statement.excluded.updated_at,
                    },
                    # Selection decisions and labels are frozen once set:
                    # only undecided (still-excluded or new) rows update.
                    where=GuardReviewSampleRow.inclusion_probability.is_(None),
                )
            )
            await session.commit()

    async def expire_missing_evaluations(self) -> int:
        """Mark selected-but-unreviewed samples whose evaluation is gone.

        Expiration is a review outcome, not a reversal of selection: the
        rows persist with their frozen inclusion probability and stay in
        historical selected totals.
        """
        async with self._session_factory() as session:
            updated = cast(
                "CursorResult[Any]",
                await session.execute(
                    update(GuardReviewSampleRow)
                    .where(
                        GuardReviewSampleRow.status == "selected",
                        ~select(GuardJudgeEvaluationRow.id)
                        .where(
                            GuardJudgeEvaluationRow.id
                            == GuardReviewSampleRow.evaluation_id
                        )
                        .exists(),
                    )
                    .values(status="expired", updated_at=datetime.now(timezone.utc))
                ),
            )
            await session.commit()
            return updated.rowcount or 0

    # --- population projection (PR3 estimation contract) ----------------------

    async def population_projection(
        self,
        *,
        guard_type: str,
        since: datetime,
        until: datetime | None = None,
    ) -> list[dict[str, Any]]:
        """Target population for estimation: latest judgment per assessment, THEN eligibility.

        This is the executable population contract for the estimator. It
        mirrors the agreement-matrix semantics exactly, computed from the
        persistent frame, restricted to the bounded conversation-window
        architecture era (``GUARD_BOUNDED_WINDOW_CUTOVER``) — the same
        eligible population as the default review queue and the sampling
        coverage:

        - Units are judged evaluations; for each assessment the LATEST
          frame row (by ``evaluation_created_at DESC, id DESC``) is the
          population unit — an assessment whose latest judgment is
          operationally excluded is NOT in the population, even when an
          older eligible judgment exists (the matrix's order of
          operations, preserved).
        - Each returned unit carries its own frozen
          ``inclusion_probability`` and ``sampling_policy_version``
          (decided once, never rewritten), plus the current human label.
        - Superseded rows (older judgments for the same assessment,
          including labeled ones) are NOT returned and their labels are
          NOT transferred to the current unit: an assessment whose
          current unit is unlabeled is non-response, not a substituted
          observation from a superseded evaluation. Superseded labels
          stay in the frame for audit only.
        - Pre-cutover units (created before the bounded-window
          architecture went to production) are excluded from this
          population: their frame rows and any labels are preserved for
          audit, never deleted or resampled — they are simply not part
          of the default estimation population of the current
          architecture.
        - Window filters use ``evaluation_created_at`` (the judged
          evaluation's creation — the same field the matrix windows on),
          NOT the frame-row persistence timestamps. For windows within
          the evaluation retention period this equals the displayed
          matrix population; beyond retention the projection is a
          documented superset (the matrix can no longer display rows
          its source table has deleted).
        - Residual caveat: the matrix ranks same-assessment judgments by
          (created_at, updated_at, id); the projection uses
          (evaluation_created_at, id). Same-assessment evaluations are
          enqueued at distinct times (one per judge prompt version,
          conflict-guarded), so the ordering never diverges in
          practice; ``id`` is the deterministic final tiebreak.
        """
        async with self._session_factory() as session:
            result = await session.execute(
                text(
                    """
                    SELECT sample_id, evaluation_id, assessment_id, guard_type, situation_key,
                           analyzer_decision, judge_decision,
                           analyzer_model, analyzer_prompt_version,
                           analyzer_version, judge_model,
                           judge_prompt_version,
                           inclusion_probability, sampling_policy_version,
                           status, human_label, exclusion_reason,
                           evaluation_created_at, selection_decided_at,
                           created_at
                    FROM (
                        SELECT s.id::text AS sample_id,
                               s.evaluation_id::text AS evaluation_id,
                               s.assessment_id::text AS assessment_id,
                               s.guard_type, s.situation_key, s.analyzer_decision,
                               s.judge_decision, s.analyzer_model,
                               s.analyzer_prompt_version,
                               s.analyzer_version, s.judge_model,
                               s.judge_prompt_version,
                               s.inclusion_probability,
                               s.sampling_policy_version, s.status,
                               s.human_label, s.exclusion_reason,
                               s.evaluation_created_at,
                               s.selection_decided_at, s.created_at,
                               row_number() OVER (
                                   PARTITION BY s.guard_type, s.assessment_id, s.situation_key
                                   ORDER BY s.evaluation_created_at DESC,
                                            s.id DESC
                               ) AS rn
                        FROM guard_review_samples AS s
                        WHERE s.guard_type = :guard_type
                          AND s.evaluation_created_at >= :since
                          AND s.evaluation_created_at
                              >= :architecture_cutover
                          AND (CAST(:until AS timestamptz) IS NULL
                               OR s.evaluation_created_at < :until)
                    ) AS ranked
                    WHERE ranked.rn = 1 AND ranked.status <> 'excluded'
                    ORDER BY ranked.evaluation_created_at, ranked.sample_id
                    """
                ),
                {
                    "guard_type": guard_type,
                    "since": since,
                    "until": until,
                    "architecture_cutover": GUARD_BOUNDED_WINDOW_CUTOVER,
                },
            )
            return [dict(row) for row in result.mappings().all()]

    # --- review queue -------------------------------------------------------

    async def queue(
        self,
        *,
        status: str | None = None,
        guard_type: str | None = None,
        analyzer_prompt_version: str | None = None,
        judge_prompt_version: str | None = None,
        since: datetime | None = None,
        limit: int = 50,
        before_created_at: datetime | None = None,
        before_id: str | None = None,
    ) -> dict[str, Any]:
        """FIFO queue ordered by the original evaluation creation time.

        Restricted to the bounded conversation-window architecture era
        (``GUARD_BOUNDED_WINDOW_CUTOVER``) AND the same
        latest-evaluation-per-assessment eligibility semantics as
        ``population_projection`` (latest frame row per assessment within
        the post-cutover era, then status): pre-cutover selections stay
        in the frame (preserved, never resampled) and superseded
        evaluations never consume annotation effort — the queue, the
        sampling coverage and the estimator share one eligible
        population.

        Pending (``selected``) items never expose analyzer/judge
        decisions, models, or the stratum — the representative review is
        blind until the initial label is submitted.
        """
        await self.expire_missing_evaluations()
        limit = min(max(limit, 1), 100)
        # Same eligibility semantics as population_projection: latest frame
        # row per assessment (within the post-cutover era), then the status
        # filters — superseded evaluations never consume annotation effort.
        clauses = [
            "(CAST(:guard_type AS text) IS NULL OR guard_type = :guard_type)",
            "(CAST(:status AS text) IS NULL OR status = :status)",
            "(CAST(:analyzer_prompt_version AS text) IS NULL OR analyzer_prompt_version = :analyzer_prompt_version)",
            "(CAST(:judge_prompt_version AS text) IS NULL OR judge_prompt_version = :judge_prompt_version)",
            "evaluation_created_at >= :architecture_cutover",
            "(CAST(:since AS timestamptz) IS NULL OR evaluation_created_at >= :since)",
            (
                "id IN ("
                "  SELECT id FROM ("
                "    SELECT id, row_number() OVER ("
                "      PARTITION BY guard_type, assessment_id, situation_key"
                "      ORDER BY evaluation_created_at DESC, id DESC) AS rn"
                "    FROM guard_review_samples"
                "    WHERE evaluation_created_at >= :architecture_cutover"
                "  ) ranked WHERE ranked.rn = 1"
                ")"
            ),
            (
                "(CAST(:before_created_at AS timestamptz) IS NULL OR "
                "(evaluation_created_at, id) > (:before_created_at, "
                "CAST(:before_id AS uuid)))"
            ),
        ]
        async with self._session_factory() as session:
            result = await session.execute(
                text(
                    "SELECT id::text AS sample_id, guard_type, status, "
                    "human_label, reviewer_user_id::text AS reviewer_user_id, "
                    "reviewed_at, analyzer_decision, judge_decision, "
                    "inclusion_probability, sampling_policy_version, "
                    "exclusion_reason, evaluation_created_at, created_at, "
                    "evaluation_id::text AS evaluation_id "
                    "FROM guard_review_samples WHERE "
                    + " AND ".join(clauses)
                    + " ORDER BY evaluation_created_at ASC, id ASC LIMIT :limit"
                ),
                {
                    "guard_type": guard_type,
                    "status": status,
                    "analyzer_prompt_version": analyzer_prompt_version,
                    "judge_prompt_version": judge_prompt_version,
                    "architecture_cutover": GUARD_BOUNDED_WINDOW_CUTOVER,
                    "since": since,
                    "before_created_at": before_created_at,
                    "before_id": before_id,
                    "limit": limit + 1,
                },
            )
            rows = [dict(row) for row in result.mappings().all()]
        has_more = len(rows) > limit
        rows = rows[:limit]
        items = []
        for row in rows:
            item: dict[str, Any] = {
                "sample_id": row["sample_id"],
                "guard_type": row["guard_type"],
                "status": row["status"],
                "evaluation_created_at": row["evaluation_created_at"].isoformat(),
            }
            if row["status"] != "selected":
                item.update(
                    {
                        "analyzer_decision": row["analyzer_decision"],
                        "judge_decision": row["judge_decision"],
                        "human_label": row["human_label"],
                        "reviewed_at": (
                            row["reviewed_at"].isoformat()
                            if row["reviewed_at"]
                            else None
                        ),
                        "reviewer_user_id": row["reviewer_user_id"],
                    }
                )
            items.append(item)
        next_cursor = None
        if has_more and rows:
            next_cursor = {
                "created_at": rows[-1]["evaluation_created_at"].isoformat(),
                "id": rows[-1]["sample_id"],
            }
        stats = (
            await self.stats(
                guard_type=guard_type,
                analyzer_prompt_version=analyzer_prompt_version,
                judge_prompt_version=judge_prompt_version,
                since=since,
            )
            if guard_type or analyzer_prompt_version or judge_prompt_version or since
            else await self.stats()
        )
        return {
            "items": items,
            "next_cursor": next_cursor,
            "stats": stats,
        }

    async def stats(
        self,
        *,
        guard_type: str | None = None,
        analyzer_prompt_version: str | None = None,
        judge_prompt_version: str | None = None,
        since: datetime | None = None,
    ) -> dict[str, Any]:
        """Frame counters over the eligible population.

        The queue, coverage and estimator share the eligible population —
        latest frame row per assessment within the post-cutover era (the
        ``population_projection`` semantics) — so the primary counters
        exclude pre-cutover rows and superseded evaluations; the
        pre-cutover breakdown is reported alongside (historical selections
        are preserved in the frame — never deleted or resampled).
        """
        async with self._session_factory() as session:
            result = await session.execute(
                text(
                    """
                    WITH eligible AS (
                        SELECT id, status, human_label FROM (
                            SELECT s.id, s.status, s.human_label, s.guard_type, s.analyzer_prompt_version, s.judge_prompt_version,
                                   row_number() OVER (
                                       PARTITION BY s.guard_type, s.assessment_id, s.situation_key
                                       ORDER BY s.evaluation_created_at DESC,
                                                s.id DESC
                                   ) AS rn
                            FROM guard_review_samples s
                            WHERE s.evaluation_created_at
                                  >= :architecture_cutover
                              AND (CAST(:since AS timestamptz) IS NULL OR s.evaluation_created_at >= :since)
                         ) ranked WHERE ranked.rn = 1
                          AND (CAST(:guard_type AS text) IS NULL OR guard_type = :guard_type)
                          AND (CAST(:analyzer_prompt_version AS text) IS NULL OR analyzer_prompt_version = :analyzer_prompt_version)
                          AND (CAST(:judge_prompt_version AS text) IS NULL OR judge_prompt_version = :judge_prompt_version)
                    )
                    SELECT TRUE AS pre_cutover, status,
                           coalesce(human_label, '') AS label, count(*) AS count
                    FROM guard_review_samples
                    WHERE evaluation_created_at < :architecture_cutover
                      AND (CAST(:since AS timestamptz) IS NULL OR evaluation_created_at >= :since)
                      AND (CAST(:guard_type AS text) IS NULL OR guard_type = :guard_type)
                      AND (CAST(:analyzer_prompt_version AS text) IS NULL OR analyzer_prompt_version = :analyzer_prompt_version)
                          AND (CAST(:judge_prompt_version AS text) IS NULL OR judge_prompt_version = :judge_prompt_version)
                    GROUP BY status, coalesce(human_label, '')
                    UNION ALL
                    SELECT FALSE, status, coalesce(human_label, ''),
                           count(*)
                    FROM eligible
                    GROUP BY status, coalesce(human_label, '')
                    """
                ),
                {
                    "architecture_cutover": GUARD_BOUNDED_WINDOW_CUTOVER,
                    "guard_type": guard_type,
                    "since": since,
                    "analyzer_prompt_version": analyzer_prompt_version,
                    "judge_prompt_version": judge_prompt_version,
                },
            )
            rows = [dict(row) for row in result.mappings().all()]
        counters: dict[str, int] = {
            "selected_pending": 0,
            "reviewed_true": 0,
            "reviewed_false": 0,
            "reviewed_alert": 0,
            "reviewed_no_alert": 0,
            "reviewed_review": 0,
            "reviewed_insufficient_information": 0,
            "expired": 0,
            "not_selected": 0,
            "excluded": 0,
            "pre_cutover_selected_pending": 0,
            "pre_cutover_reviewed": 0,
            "pre_cutover_expired": 0,
        }
        for row in rows:
            status, label, count = (
                row["status"],
                row["label"],
                int(row["count"]),
            )
            if row["pre_cutover"]:
                if status == "selected":
                    counters["pre_cutover_selected_pending"] += count
                elif status == "reviewed":
                    counters["pre_cutover_reviewed"] += count
                elif status == "expired":
                    counters["pre_cutover_expired"] += count
                continue
            if status == "selected":
                counters["selected_pending"] += count
            elif status == "reviewed":
                counters[f"reviewed_{label}"] = (
                    counters.get(f"reviewed_{label}", 0) + count
                )
            elif status in ("expired", "not_selected", "excluded"):
                counters[status] += count
        reviewed = (
            counters["reviewed_true"]
            + counters["reviewed_false"]
            + counters["reviewed_alert"]
            + counters["reviewed_no_alert"]
            + counters["reviewed_review"]
            + counters["reviewed_insufficient_information"]
        )
        # Expiration is a review outcome, not a reversal of selection —
        # expired samples remain part of the selected totals.
        counters["selected_total"] = (
            counters["selected_pending"] + reviewed + counters["expired"]
        )
        counters["reviewed"] = reviewed
        # Architecture restriction reporting: how many selected samples
        # remain eligible, and how many historical selections it excludes.
        counters["pre_cutover_selected_total"] = (
            counters["pre_cutover_selected_pending"]
            + counters["pre_cutover_reviewed"]
            + counters["pre_cutover_expired"]
        )
        return counters

    async def record_cognitive_exposure(
        self, *, assessment_ids: list[str], reviewer_user_id: str
    ) -> None:
        """Audit identified Cognitive model output before returning an investigation list.

        An assessment-level disclosure conservatively exposes all its situations.
        Do not record the blind review surface here.
        """
        if not assessment_ids:
            return
        async with self._session_factory() as session:
            await session.execute(
                text("""
                INSERT INTO guard_judge_review_events
                    (evaluation_id, reviewer_user_id, event_type)
                SELECT j.id, CAST(:reviewer AS uuid), 'snapshot_viewed'
                FROM guard_judge_evaluations j
                WHERE j.guard_type = 'cognitive'
                  AND j.assessment_id::text = ANY(CAST(:ids AS text[]))
                  AND NOT EXISTS (
                    SELECT 1 FROM guard_judge_review_events e
                    WHERE e.evaluation_id = j.id AND e.sample_id IS NULL
                      AND e.event_type = 'snapshot_viewed'
                      AND e.reviewer_user_id = CAST(:reviewer AS uuid)
                  )
            """),
                {"ids": sorted(set(assessment_ids)), "reviewer": reviewer_user_id},
            )
            await session.commit()

    async def sample_detail(
        self, *, sample_id: str, reviewer_user_id: str
    ) -> dict[str, Any] | None:
        """Blind payload while pending; revealed payload once labeled."""
        await self.expire_missing_evaluations()
        async with self._session_factory() as session:
            row = (
                await session.execute(
                    select(GuardReviewSampleRow).where(
                        GuardReviewSampleRow.id == UUID(sample_id)
                    )
                )
            ).scalar_one_or_none()
            if row is None or row.status in ("not_selected", "excluded"):
                return None
            evaluation = (
                await session.execute(
                    select(GuardJudgeEvaluationRow).where(
                        GuardJudgeEvaluationRow.id == row.evaluation_id
                    )
                )
            ).scalar_one_or_none()
            if row.status == "reviewed":
                if evaluation is not None:
                    session.add(
                        GuardJudgeReviewEventRow(
                            evaluation_id=row.evaluation_id,
                            sample_id=row.id,
                            reviewer_user_id=reviewer_user_id,
                            event_type="snapshot_viewed",
                        )
                    )
                history = await self._label_history(session, str(row.id))
                await session.commit()
                return self._revealed_payload(row, evaluation, history)
            if evaluation is None:
                if row.status == "selected":
                    row.status = "expired"
                    row.updated_at = datetime.now(timezone.utc)
                    await session.commit()
                return {"sample_id": sample_id, "status": "expired"}
            session.add(
                GuardJudgeReviewEventRow(
                    evaluation_id=row.evaluation_id,
                    sample_id=row.id,
                    reviewer_user_id=reviewer_user_id,
                    event_type="snapshot_viewed",
                )
            )
            await session.commit()
            return {
                "sample_id": str(row.id),
                "guard_type": row.guard_type,
                "status": row.status,
                "evaluation_created_at": row.evaluation_created_at.isoformat(),
                "serialized_input": (
                    _blind_cognitive_input(evaluation.serialized_input)
                    if row.guard_type == "cognitive"
                    else evaluation.serialized_input
                ),
            }

    async def record_label(
        self,
        *,
        sample_id: str,
        reviewer_user_id: str,
        label: str,
        category: str | None = None,
        child_role: str | None = None,
        session: AsyncSession | None = None,
    ) -> dict[str, Any] | None:
        """Append a representative_review event + update the projection.

        One transaction: the append-only event preserves the previous
        label, reviewer, timestamp and auxiliary-label payload (permanent
        audit trail — sample-keyed events survive evaluation retention);
        the sample row carries the latest valid label used for
        estimation. The OPTIONAL auxiliary labels (Security ``category`` +
        ``child_role``, Exposure/Newsletter ``category``) are explicitly
        human-validated supplementary labels collected blind; the binary
        decision in ``human_verdict`` stays the only estimation input.

        Pass ``session`` to run inside a caller-owned transaction (no
        commit/rollback here) so the label and the regression-candidate
        reconciliation it triggers commit atomically — a crash between
        the two can never leave a superseded approval un-marked.
        """
        if label not in (*_LABELS, *COGNITIVE_DECISIONS):
            raise ValueError("invalid human label")
        payload = self._auxiliary_payload(category, child_role)
        now = datetime.now(timezone.utc)
        if session is not None:
            return await self._record_label(
                session,
                sample_id=sample_id,
                reviewer_user_id=reviewer_user_id,
                label=label,
                payload=payload,
                now=now,
                commit=False,
            )
        async with self._session_factory() as own:
            return await self._record_label(
                own,
                sample_id=sample_id,
                reviewer_user_id=reviewer_user_id,
                label=label,
                payload=payload,
                now=now,
                commit=True,
            )

    async def _record_label(
        self,
        session: AsyncSession,
        *,
        sample_id: str,
        reviewer_user_id: str,
        label: str,
        payload: dict[str, Any] | None,
        now: datetime,
        commit: bool,
    ) -> dict[str, Any] | None:
        async def _discard() -> None:
            return None

        if commit:
            rollback = session.rollback
        else:
            # A caller-owned transaction: no rollback on early exits (the
            # caller decides; nothing has been written).
            rollback = _discard
        row = (
            await session.execute(
                select(GuardReviewSampleRow)
                .where(GuardReviewSampleRow.id == UUID(sample_id))
                .with_for_update()
            )
        ).scalar_one_or_none()
        if row is None or row.status in ("not_selected", "excluded"):
            await rollback()
            return None
        allowed = COGNITIVE_LABELS if row.guard_type == "cognitive" else _LABELS
        if label not in allowed:
            await rollback()
            raise ValueError("invalid human label for guard type")
        if row.guard_type == "cognitive" and payload:
            await rollback()
            raise ValueError(
                "cognitive representative labels do not carry legacy auxiliary labels"
            )
        if payload:
            error = validate_representative_auxiliary_labels(
                row.guard_type,
                label,
                payload.get("category"),
                payload.get("child_role"),
            )
            if error is not None:
                await rollback()
                raise ValueError(error)
        if row.status == "expired":
            await rollback()
            return {"sample_id": sample_id, "status": "expired"}
        evaluation = (
            await session.execute(
                select(GuardJudgeEvaluationRow).where(
                    GuardJudgeEvaluationRow.id == row.evaluation_id
                )
            )
        ).scalar_one_or_none()
        if evaluation is None:
            # The conversation is gone under the retention policy —
            # a blind re-review is impossible; the label is final.
            await rollback()
            return {"sample_id": sample_id, "status": "expired"}
        event = GuardJudgeReviewEventRow(
            evaluation_id=None,
            sample_id=row.id,
            reviewer_user_id=reviewer_user_id,
            event_type="representative_review",
            human_verdict=label,
        )
        if payload is not None:
            # SQLAlchemy's JSONB bind serializes None to JSON null (not
            # SQL NULL), which the ground-truth CHECK rejects — only set
            # the attribute when an auxiliary payload exists.
            event.ground_truth = payload
        session.add(event)
        row.human_label = label
        row.reviewer_user_id = reviewer_user_id
        row.reviewed_at = now
        row.status = "reviewed"
        row.updated_at = now
        history = await self._label_history(session, str(row.id))
        if commit:
            await session.commit()
        return self._revealed_payload(row, evaluation, history)

    @staticmethod
    def _auxiliary_payload(
        category: str | None, child_role: str | None
    ) -> dict[str, Any] | None:
        """The auxiliary-label event payload (NULL when none supplied)."""
        payload: dict[str, Any] = {}
        if category is not None:
            payload["category"] = category
        if child_role is not None:
            payload["child_role"] = child_role
        return payload or None

    async def _label_history(
        self, session: AsyncSession, sample_id: str
    ) -> list[dict[str, Any]]:
        result = await session.execute(
            text(
                "SELECT human_verdict, reviewer_user_id::text AS reviewer_user_id, "
                "created_at, ground_truth FROM guard_judge_review_events "
                "WHERE sample_id = CAST(:sample_id AS uuid) "
                "AND event_type = 'representative_review' "
                "ORDER BY created_at DESC"
            ),
            {"sample_id": sample_id},
        )
        return [
            {
                "human_label": row["human_verdict"],
                "reviewer_user_id": row["reviewer_user_id"],
                "reviewed_at": row["created_at"].isoformat(),
                "auxiliary_labels": dict(row["ground_truth"] or {}),
            }
            for row in result.mappings().all()
        ]

    def _revealed_payload(
        self,
        row: GuardReviewSampleRow,
        evaluation: GuardJudgeEvaluationRow | None,
        history: list[dict[str, Any]],
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "sample_id": str(row.id),
            "guard_type": row.guard_type,
            "status": row.status,
            "evaluation_created_at": row.evaluation_created_at.isoformat(),
            "selection_decided_at": (
                row.selection_decided_at.isoformat()
                if row.selection_decided_at
                else None
            ),
            "analyzer_decision": row.analyzer_decision,
            "judge_decision": row.judge_decision,
            "analyzer_model": row.analyzer_model,
            "analyzer_prompt_version": row.analyzer_prompt_version,
            "analyzer_version": row.analyzer_version,
            "judge_model": row.judge_model,
            "judge_prompt_version": row.judge_prompt_version,
            "inclusion_probability": (
                float(row.inclusion_probability)
                if row.inclusion_probability is not None
                else None
            ),
            "sampling_policy_version": row.sampling_policy_version,
            "exclusion_reason": row.exclusion_reason,
            "human_label": row.human_label,
            "reviewed_at": row.reviewed_at.isoformat() if row.reviewed_at else None,
            "reviewer_user_id": (
                str(row.reviewer_user_id) if row.reviewer_user_id else None
            ),
            "label_history": history,
            "evaluation_id": str(row.evaluation_id),
            # Current auxiliary labels (latest event's payload — optional,
            # blind-collected, decision-independent supplementary labels
            # for regression candidates; the estimator never reads them).
            "auxiliary_labels": (history[0]["auxiliary_labels"] if history else {}),
            # Revealed-model explanations (post-label only): the persisted
            # assessment-time outputs — the reviewer judges the conversation
            # blind first, then sees why the models decided as they did.
            "agreement_stratum": (
                f"{row.analyzer_decision}/{row.judge_decision}"
                if row.analyzer_decision is not None and row.judge_decision is not None
                else None
            ),
            "analyzer_reason": (
                (evaluation.analyzer_output or {}).get("reason")
                if evaluation is not None
                else None
            ),
            "judge_correction": (
                (evaluation.judge_result or {}).get("expected_correction")
                if evaluation is not None
                else None
            ),
            "judge_failure_categories": (
                (evaluation.judge_result or {}).get("failure_categories") or []
                if evaluation is not None
                else []
            ),
        }
        if evaluation is not None:
            payload["serialized_input"] = evaluation.serialized_input
        return payload
