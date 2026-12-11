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
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, cast
from uuid import UUID

from sqlalchemy import CursorResult, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from echo_v2.persistence.orm import (
    GuardJudgeEvaluationRow,
    GuardJudgeReviewEventRow,
    GuardReviewSampleRow,
)
from echo_v2.services.guard_judges_service import (
    _ALL_JUDGED_EVALUATIONS_CTE,
    _BINARY_ANALYZER_VERSION,
)

__all__ = [
    "GuardReviewFrameDecision",
    "GuardReviewSamplingPolicy",
    "GuardReviewSamplingService",
]

_logger = logging.getLogger("echo_v2.services.guard_review_sampling")

_SWEEP_BATCH_SIZE = 500
_LABELS = ("true", "false", "insufficient_information")
# Exclusion reasons whose evaluation may still transition (retry or
# judgment completion) — the sweep keeps re-observing only these rows.
_TRANSIENT_EXCLUSION_REASONS = (
    "judgment_pending",
    "judgment_not_completed",
    "execution_failure",
)


@dataclass(frozen=True)
class GuardReviewSamplingPolicy:
    """Fixed stratified sampling policy: 100% for any-true strata, FF configurable.

    ``version`` encodes the FF probability so inclusion-probability
    changes are distinguishable per recorded row.
    """

    ff_rate: float
    seed: str = "echo-guard-review-sampling-v1"

    def __post_init__(self) -> None:
        if not 0.0 <= self.ff_rate <= 1.0:
            raise ValueError("ff_rate must be between 0 and 1")

    @property
    def version(self) -> str:
        return f"stratified-v1:ff={self.ff_rate}"

    def inclusion_probability(
        self, *, analyzer_decision: str, judge_decision: str
    ) -> float:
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


class GuardReviewSamplingService:
    """Sweep, queue, blind review, and label recording."""

    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        policy: GuardReviewSamplingPolicy,
        security_retention_days: int,
        exposure_retention_days: int,
        sweep_interval_seconds: float = 3600.0,
        batch_size: int = _SWEEP_BATCH_SIZE,
    ) -> None:
        self._session_factory = session_factory
        self._policy = policy
        self._retention_days = {
            "security": security_retention_days,
            "exposure": exposure_retention_days,
        }
        self._sweep_interval_seconds = sweep_interval_seconds
        self._batch_size = batch_size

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
        retention window is silently missed. Batches are independent
        transactions — a crash mid-drain resumes on the next sweep.
        """
        now = now or datetime.now(timezone.utc)
        recorded = 0
        while True:
            rows = await self._candidate_rows(now=now, limit=self._batch_size)
            if not rows:
                break
            decisions = [self._frame_decision(row) for row in rows]
            await self._record_frame(decisions)
            recorded += len(decisions)
            if len(rows) < self._batch_size:
                break
        expired = await self.expire_missing_evaluations()
        if expired:
            _logger.info("Guard review samples expired=%d", expired)
        return recorded

    async def _candidate_rows(
        self, *, now: datetime, limit: int
    ) -> list[dict[str, Any]]:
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
                    WHERE NOT EXISTS (
                        SELECT 1 FROM guard_review_samples AS s
                        WHERE s.evaluation_id = l.id
                          AND (s.inclusion_probability IS NOT NULL
                               OR s.exclusion_reason NOT IN
                                   ('judgment_pending', 'judgment_not_completed',
                                    'execution_failure'))
                    )
                    ORDER BY l.created_at
                    LIMIT :limit
                    """
                ),
                {
                    "security_since": now
                    - timedelta(days=self._retention_days["security"]),
                    "exposure_since": now
                    - timedelta(days=self._retention_days["exposure"]),
                    "binary_analyzer_version": _BINARY_ANALYZER_VERSION,
                    "limit": limit,
                },
            )
            return [dict(row) for row in result.mappings().all()]

    def _frame_decision(self, row: dict[str, Any]) -> GuardReviewFrameDecision:
        exclusion_reason = row["exclusion_reason"]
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
            sampling_policy_version=self._policy.version,
        )

    async def _record_frame(self, decisions: list[GuardReviewFrameDecision]) -> None:
        if not decisions:
            return
        values = [
            {
                "evaluation_id": decision.evaluation_id,
                "assessment_id": decision.assessment_id,
                "guard_type": decision.guard_type,
                "analyzer_decision": decision.analyzer_decision,
                "judge_decision": decision.judge_decision,
                "analyzer_model": decision.analyzer_model,
                "analyzer_prompt_version": decision.analyzer_prompt_version,
                "analyzer_version": decision.analyzer_version,
                "judge_model": decision.judge_model,
                "judge_prompt_version": decision.judge_prompt_version,
                "inclusion_probability": decision.inclusion_probability,
                "sampling_policy_version": decision.sampling_policy_version,
                "status": (
                    "excluded"
                    if decision.exclusion_reason is not None
                    else ("selected" if decision.selected else "not_selected")
                ),
                "exclusion_reason": decision.exclusion_reason,
                "evaluation_created_at": decision.evaluation_created_at,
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

    # --- review queue -------------------------------------------------------

    async def queue(
        self,
        *,
        status: str | None = None,
        guard_type: str | None = None,
        limit: int = 50,
        before_created_at: datetime | None = None,
        before_id: str | None = None,
    ) -> dict[str, Any]:
        """FIFO queue ordered by the original evaluation creation time.

        Pending (``selected``) items never expose analyzer/judge
        decisions, models, or the stratum — the representative review is
        blind until the initial label is submitted.
        """
        await self.expire_missing_evaluations()
        limit = min(max(limit, 1), 100)
        clauses = [
            "(CAST(:guard_type AS text) IS NULL OR guard_type = :guard_type)",
            "(CAST(:status AS text) IS NULL OR status = :status)",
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
        stats = await self.stats()
        return {
            "items": items,
            "next_cursor": next_cursor,
            "stats": stats,
        }

    async def stats(self) -> dict[str, Any]:
        async with self._session_factory() as session:
            result = await session.execute(
                text(
                    "SELECT status, coalesce(human_label, '') AS label, "
                    "count(*) AS count FROM guard_review_samples "
                    "GROUP BY status, coalesce(human_label, '')"
                )
            )
            rows = [dict(row) for row in result.mappings().all()]
        counters: dict[str, int] = {
            "selected_pending": 0,
            "reviewed_true": 0,
            "reviewed_false": 0,
            "reviewed_insufficient_information": 0,
            "expired": 0,
            "not_selected": 0,
            "excluded": 0,
        }
        for row in rows:
            status, label, count = (
                row["status"],
                row["label"],
                int(row["count"]),
            )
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
            + counters["reviewed_insufficient_information"]
        )
        # Expiration is a review outcome, not a reversal of selection —
        # expired samples remain part of the selected totals.
        counters["selected_total"] = (
            counters["selected_pending"] + reviewed + counters["expired"]
        )
        counters["reviewed"] = reviewed
        return counters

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
                "serialized_input": evaluation.serialized_input,
            }

    async def record_label(
        self,
        *,
        sample_id: str,
        reviewer_user_id: str,
        label: str,
    ) -> dict[str, Any] | None:
        """Append a representative_review event + update the projection.

        One transaction: the append-only event preserves the previous
        label, reviewer, and timestamp (permanent audit trail —
        sample-keyed events survive evaluation retention); the sample row
        carries the latest valid label used for estimation.
        """
        if label not in _LABELS:
            raise ValueError("invalid human label")
        now = datetime.now(timezone.utc)
        async with self._session_factory() as session:
            row = (
                await session.execute(
                    select(GuardReviewSampleRow)
                    .where(GuardReviewSampleRow.id == UUID(sample_id))
                    .with_for_update()
                )
            ).scalar_one_or_none()
            if row is None or row.status in ("not_selected", "excluded"):
                await session.rollback()
                return None
            if row.status == "expired":
                await session.rollback()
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
                await session.rollback()
                return {"sample_id": sample_id, "status": "expired"}
            session.add(
                GuardJudgeReviewEventRow(
                    evaluation_id=None,
                    sample_id=row.id,
                    reviewer_user_id=reviewer_user_id,
                    event_type="representative_review",
                    human_verdict=label,
                )
            )
            row.human_label = label
            row.reviewer_user_id = reviewer_user_id
            row.reviewed_at = now
            row.status = "reviewed"
            history = await self._label_history(session, str(row.id))
            await session.commit()
            return self._revealed_payload(row, evaluation, history)

    async def _label_history(
        self, session: AsyncSession, sample_id: str
    ) -> list[dict[str, Any]]:
        result = await session.execute(
            text(
                "SELECT human_verdict, reviewer_user_id::text AS reviewer_user_id, "
                "created_at FROM guard_judge_review_events "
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
        }
        if evaluation is not None:
            payload["serialized_input"] = evaluation.serialized_input
        return payload
