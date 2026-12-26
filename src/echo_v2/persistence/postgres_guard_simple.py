"""PostgreSQL persistence for isolated Baseline B assessment history."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Any, cast

from sqlalchemy import CursorResult, and_, desc, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from echo_v2.domain.guard_exposure import ExposureAssessment
from echo_v2.domain.guard_judge_evaluation import GuardJudgeJobPayload
from echo_v2.domain.guard_newsletter import NewsletterAssessment, NewsletterCategory
from echo_v2.domain.guard_simple import ChildRole, SafetyAssessment, SecurityCategory
from echo_v2.domain.newsletter_v2 import NewsletterPostAssessment
from echo_v2.persistence.guard_judge_evaluations import enqueue_guard_judge_job
from echo_v2.persistence.guard_simple_repositories import (
    BatchCommitOutcome,
    GuardAnalysisContextConflictError,
    GuardProcessingIntegrityError,
    NewsletterCommitOutcome,
    NewsletterV2CommitOutcome,
)
from echo_v2.persistence.orm import (
    GuardChatStateRow,
    GuardNewsletterAssessmentRow,
    GuardSimpleAssessmentRow,
    MessageRow,
    NewsletterPostAssessmentRow,
)
from echo_v2.persistence.postgres_guard_exposure import (
    find_existing_exposure_id,
    insert_exposure_in_session,
)

_logger = logging.getLogger("echo_v2.persistence.postgres_guard_simple")


class PostgresGuardSimpleAssessmentRepository:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    async def save(self, assessment: SafetyAssessment) -> str:
        values: dict[str, Any] = {
            "child_user_id": assessment.child_user_id,
            "connection_id": assessment.connection_id,
            "chat_id": assessment.chat_id,
            "chat_type": assessment.chat_type,
            "chat_name": assessment.chat_name,
            "timezone": assessment.timezone,
            "window_start": assessment.window_start,
            "window_end": assessment.window_end,
            "parent_should_know": assessment.parent_should_know,
            "child_role": assessment.child_role.value,
            "category": assessment.category.value if assessment.category else None,
            "summary": assessment.summary,
            "reason": assessment.reason,
            "evidence_message_ids": list(assessment.evidence_message_ids),
            "input_message_ids": list(assessment.input_message_ids),
            "input_content_hash": assessment.input_content_hash,
            "model": assessment.model,
            "prompt_version": assessment.prompt_version,
            "analyzer_version": assessment.analyzer_version,
            "truncated": assessment.truncated,
            "omitted_message_count": assessment.omitted_message_count,
            "identity_verified": assessment.identity_verified,
            "identity_reason": assessment.identity_reason,
            "diagnostics": _json_safe_diagnostics(assessment.diagnostics),
            "created_at": assessment.created_at or datetime.now(timezone.utc),
            "first_detected_at": assessment.first_detected_at,
            "last_evidence_at": assessment.last_evidence_at,
        }
        if assessment.id is not None:
            values["id"] = assessment.id
        async with self._session_factory() as session:
            result = await session.execute(
                pg_insert(GuardSimpleAssessmentRow)
                .values(values)
                .returning(GuardSimpleAssessmentRow.id)
            )
            assessment_id = str(result.scalar_one())
            await session.commit()
            return assessment_id

    async def get(self, assessment_id: str) -> SafetyAssessment | None:
        async with self._session_factory() as session:
            row = (
                await session.execute(
                    select(GuardSimpleAssessmentRow).where(
                        GuardSimpleAssessmentRow.id == assessment_id
                    )
                )
            ).scalar_one_or_none()
            return _to_domain(row) if row is not None else None

    async def list_for_chat(
        self, *, child_user_id: str, chat_id: str, limit: int = 100
    ) -> list[SafetyAssessment]:
        async with self._session_factory() as session:
            rows = (
                (
                    await session.execute(
                        select(GuardSimpleAssessmentRow)
                        .where(
                            GuardSimpleAssessmentRow.child_user_id == child_user_id,
                            GuardSimpleAssessmentRow.chat_id == chat_id,
                        )
                        .order_by(
                            desc(GuardSimpleAssessmentRow.created_at),
                            desc(GuardSimpleAssessmentRow.id),
                        )
                        .limit(max(0, limit))
                    )
                )
                .scalars()
                .all()
            )
            return [_to_domain(row) for row in reversed(rows)]

    async def list_for_children(
        self,
        *,
        child_user_ids: list[str],
        created_after: datetime | None = None,
        created_before: datetime | None = None,
        chat_id: str | None = None,
        chat_name: str | None = None,
        decision: str | None = None,
        limit: int = 50,
        before: tuple[datetime, str] | None = None,
    ) -> list[SafetyAssessment]:
        if not child_user_ids or limit <= 0:
            return []
        filters: list[Any] = [
            GuardSimpleAssessmentRow.child_user_id.in_(child_user_ids)
        ]
        if created_after is not None:
            filters.append(GuardSimpleAssessmentRow.created_at >= created_after)
        if created_before is not None:
            filters.append(GuardSimpleAssessmentRow.created_at < created_before)
        if chat_id is not None:
            filters.append(GuardSimpleAssessmentRow.chat_id == chat_id)
        if chat_name and chat_name.strip():
            filters.append(
                GuardSimpleAssessmentRow.chat_name.icontains(
                    chat_name.strip(), autoescape=True
                )
            )
        if decision == "yes":
            filters.append(GuardSimpleAssessmentRow.parent_should_know.is_(True))
        elif decision == "no":
            filters.append(GuardSimpleAssessmentRow.parent_should_know.is_(False))
        elif decision in {"unknown", "uncertain"}:
            filters.append(GuardSimpleAssessmentRow.parent_should_know.is_(None))
        if before is not None:
            before_at, before_id = before
            filters.append(
                or_(
                    GuardSimpleAssessmentRow.created_at < before_at,
                    and_(
                        GuardSimpleAssessmentRow.created_at == before_at,
                        GuardSimpleAssessmentRow.id < before_id,
                    ),
                )
            )
        async with self._session_factory() as session:
            rows = (
                (
                    await session.execute(
                        select(GuardSimpleAssessmentRow)
                        .where(*filters)
                        .order_by(
                            GuardSimpleAssessmentRow.created_at.desc(),
                            GuardSimpleAssessmentRow.id.desc(),
                        )
                        .limit(limit)
                    )
                )
                .scalars()
                .all()
            )
            return [_to_domain(row) for row in rows]

    async def count_for_children(
        self,
        *,
        child_user_ids: list[str],
        created_after: datetime | None = None,
        created_before: datetime | None = None,
        chat_id: str | None = None,
        chat_name: str | None = None,
        decision: str | None = None,
    ) -> dict[str, int]:
        if not child_user_ids:
            return {"analyzed": 0, "yes": 0, "no": 0, "unknown": 0}
        filters: list[Any] = [
            GuardSimpleAssessmentRow.child_user_id.in_(child_user_ids)
        ]
        if created_after is not None:
            filters.append(GuardSimpleAssessmentRow.created_at >= created_after)
        if created_before is not None:
            filters.append(GuardSimpleAssessmentRow.created_at < created_before)
        if chat_id is not None:
            filters.append(GuardSimpleAssessmentRow.chat_id == chat_id)
        if chat_name and chat_name.strip():
            filters.append(
                GuardSimpleAssessmentRow.chat_name.icontains(
                    chat_name.strip(), autoescape=True
                )
            )
        if decision == "yes":
            filters.append(GuardSimpleAssessmentRow.parent_should_know.is_(True))
        elif decision == "no":
            filters.append(GuardSimpleAssessmentRow.parent_should_know.is_(False))
        elif decision in {"unknown", "uncertain"}:
            filters.append(GuardSimpleAssessmentRow.parent_should_know.is_(None))
        async with self._session_factory() as session:
            rows = (
                (
                    await session.execute(
                        select(GuardSimpleAssessmentRow.parent_should_know).where(
                            *filters
                        )
                    )
                )
                .scalars()
                .all()
            )
            return {
                "analyzed": len(rows),
                "yes": sum(value is True for value in rows),
                "no": sum(value is False for value in rows),
                "unknown": sum(value is None for value in rows),
            }

    async def resolve(
        self,
        *,
        assessment_id: str,
        resolved_by: str,
        resolved_at: datetime | None = None,
    ) -> bool:
        async with self._session_factory() as session:
            result = cast(
                CursorResult[Any],
                await session.execute(
                    update(GuardSimpleAssessmentRow)
                    .where(
                        GuardSimpleAssessmentRow.id == assessment_id,
                        GuardSimpleAssessmentRow.resolved_at.is_(None),
                    )
                    .values(
                        resolved_at=resolved_at or datetime.now(timezone.utc),
                        resolved_by=resolved_by,
                    )
                ),
            )
            await session.commit()
            return result.rowcount > 0

    async def commit_batch_outcome(
        self,
        *,
        child_user_id: str,
        chat_id: str,
        target_version: int,
        assessment: SafetyAssessment,
        processed_message_ids: list[str],
        analyzed_at: datetime,
        judge_job: GuardJudgeJobPayload | None = None,
        exposure_assessment: ExposureAssessment | None = None,
        exposure_judge_job: GuardJudgeJobPayload | None = None,
        parent_should_know: bool | None = None,
        cognitive_judge_jobs: list[GuardJudgeJobPayload] | None = None,
        observed_edited_at: Mapping[str, datetime | None] | None = None,
    ) -> BatchCommitOutcome:
        """Atomically persist one analysis-batch outcome in one transaction.

        Committed batches insert the Security assessment (and its judge
        job), the Exposure assessment (and its judge job) when required,
        the per-situation Cognitive Judge jobs when supplied, and advance
        the processing checkpoint (mark the selected pendings with the
        rowcount validation, reschedule or drain). A failure anywhere
        rolls back everything, so the retry starts clean and can never
        duplicate assessments or judge jobs. Retryable (media-deferral)
        batches insert neither a new row nor a new judge job when an
        assessment with the same window ids and content hash already
        exists; a materially changed assessment gets a new immutable row
        and a fresh judgment.

        Serialized by the per-(child, chat) advisory lock the worker holds
        across analysis and persistence.
        """
        values: dict[str, Any] = {
            "child_user_id": assessment.child_user_id,
            "connection_id": assessment.connection_id,
            "chat_id": assessment.chat_id,
            "chat_type": assessment.chat_type,
            "chat_name": assessment.chat_name,
            "timezone": assessment.timezone,
            "window_start": assessment.window_start,
            "window_end": assessment.window_end,
            "parent_should_know": assessment.parent_should_know,
            "child_role": assessment.child_role.value,
            "category": assessment.category.value if assessment.category else None,
            "summary": assessment.summary,
            "reason": assessment.reason,
            "evidence_message_ids": list(assessment.evidence_message_ids),
            "input_message_ids": list(assessment.input_message_ids),
            "input_content_hash": assessment.input_content_hash,
            "model": assessment.model,
            "prompt_version": assessment.prompt_version,
            "analyzer_version": assessment.analyzer_version,
            "truncated": assessment.truncated,
            "omitted_message_count": assessment.omitted_message_count,
            "identity_verified": assessment.identity_verified,
            "identity_reason": assessment.identity_reason,
            "diagnostics": _json_safe_diagnostics(assessment.diagnostics),
            "created_at": assessment.created_at or datetime.now(timezone.utc),
            "first_detected_at": assessment.first_detected_at,
            "last_evidence_at": assessment.last_evidence_at,
        }
        if assessment.id is not None:
            values["id"] = assessment.id
        async with self._session_factory() as session:
            try:
                state = (
                    await session.execute(
                        select(GuardChatStateRow)
                        .where(
                            GuardChatStateRow.child_user_id == child_user_id,
                            GuardChatStateRow.chat_id == chat_id,
                        )
                        .with_for_update()
                    )
                ).scalar_one_or_none()
                if state is None:
                    await session.rollback()
                    return BatchCommitOutcome("missing", None, None, "missing", 0)
                # Context revision fence BEFORE any persistence path
                # (including the media-deferral branch below): a message
                # edited while the analysis was in flight makes the whole
                # outcome obsolete — nothing is persisted, no judge jobs
                # are enqueued, and the distinct conflict error lets the
                # worker retry with the updated context. Airtight without
                # new locks: this transaction holds the chat-state row
                # lock, and apply_edit takes the same lock before
                # touching any message.
                if observed_edited_at is not None:
                    await _validate_observed_revisions_in_session(
                        session, observed_edited_at, set(processed_message_ids)
                    )
                retry_at_value = assessment.diagnostics.get("next_media_retry_at")
                if isinstance(retry_at_value, str):
                    retry_at_value = datetime.fromisoformat(retry_at_value)
                retry_at = retry_at_value
                retryable = assessment.diagnostics.get(
                    "retryable_media_evidence"
                ) is True and isinstance(retry_at, datetime)
                if retryable:
                    assert retry_at is not None
                    existing_id = await find_existing_simple_id(
                        session,
                        child_user_id=child_user_id,
                        chat_id=chat_id,
                        input_message_ids=list(assessment.input_message_ids),
                        input_content_hash=assessment.input_content_hash,
                    )
                    if existing_id is not None:
                        security_id = existing_id
                    else:
                        security_id = str(
                            (
                                await session.execute(
                                    pg_insert(GuardSimpleAssessmentRow)
                                    .values(values)
                                    .returning(GuardSimpleAssessmentRow.id)
                                )
                            ).scalar_one()
                        )
                        if judge_job is not None:
                            await self._enqueue_judge_job(
                                session,
                                child_user_id=child_user_id,
                                assessment_id=security_id,
                                judge_job=judge_job,
                            )
                        for cognitive_job in cognitive_judge_jobs or []:
                            await self._enqueue_judge_job(
                                session,
                                child_user_id=child_user_id,
                                assessment_id=security_id,
                                judge_job=cognitive_job,
                            )
                    exposure_id: str | None = None
                    if exposure_assessment is not None:
                        exposure_id = await self._insert_or_existing_exposure(
                            session,
                            child_user_id=child_user_id,
                            chat_id=chat_id,
                            target_version=target_version,
                            assessment=exposure_assessment,
                            judge_job=exposure_judge_job,
                        )
                    await session.execute(
                        update(GuardChatStateRow)
                        .where(
                            GuardChatStateRow.child_user_id == child_user_id,
                            GuardChatStateRow.chat_id == chat_id,
                        )
                        .values(
                            next_analysis_at=retry_at,
                            next_analysis_reason="incomplete_media_evidence",
                            last_parent_should_know=assessment.parent_should_know,
                            last_analysis_at=analyzed_at,
                            updated_at=analyzed_at,
                        )
                    )
                    await session.commit()
                    return BatchCommitOutcome(
                        "deferred", security_id, exposure_id, "skipped", 0
                    )
                security_id = str(
                    (
                        await session.execute(
                            pg_insert(GuardSimpleAssessmentRow)
                            .values(values)
                            .returning(GuardSimpleAssessmentRow.id)
                        )
                    ).scalar_one()
                )
                if judge_job is not None:
                    await self._enqueue_judge_job(
                        session,
                        child_user_id=child_user_id,
                        assessment_id=security_id,
                        judge_job=judge_job,
                    )
                for cognitive_job in cognitive_judge_jobs or []:
                    await self._enqueue_judge_job(
                        session,
                        child_user_id=child_user_id,
                        assessment_id=security_id,
                        judge_job=cognitive_job,
                    )
                if exposure_assessment is not None:
                    exposure_id = await insert_exposure_in_session(
                        session,
                        child_user_id=child_user_id,
                        target_version=target_version,
                        assessment=exposure_assessment,
                        judge_job=exposure_judge_job,
                    )
                else:
                    exposure_id = None
                checkpoint_status, remaining = await _advance_checkpoint_in_session(
                    session,
                    child_user_id=child_user_id,
                    chat_id=chat_id,
                    processed_message_ids=processed_message_ids,
                    analyzed_at=analyzed_at,
                    parent_should_know=parent_should_know,
                    observed_edited_at=observed_edited_at,
                )
                await session.commit()
                return BatchCommitOutcome(
                    "committed", security_id, exposure_id, checkpoint_status, remaining
                )
            except Exception:
                await session.rollback()
                raise

    async def _enqueue_judge_job(
        self,
        session: AsyncSession,
        *,
        child_user_id: str,
        assessment_id: str,
        judge_job: GuardJudgeJobPayload,
    ) -> None:
        """Enqueue inside the caller's transaction; an enqueue failure is
        contained by a savepoint — the assessment itself is preserved."""
        try:
            async with session.begin_nested():
                await enqueue_guard_judge_job(
                    session,
                    child_user_id=child_user_id,
                    assessment_id=assessment_id,
                    payload=judge_job,
                )
        except Exception:
            _logger.exception(
                "failed to enqueue Security judge assessment_id=%s",
                assessment_id,
            )

    async def _insert_or_existing_exposure(
        self,
        session: AsyncSession,
        *,
        child_user_id: str,
        chat_id: str,
        target_version: int,
        assessment: ExposureAssessment,
        judge_job: GuardJudgeJobPayload | None,
    ) -> str | None:
        """Deferred batches only: reuse the unchanged Exposure assessment
        (same window ids and content hash) instead of duplicating it."""
        existing_id = await find_existing_exposure_id(
            session,
            child_user_id=child_user_id,
            chat_id=chat_id,
            input_message_ids=list(assessment.input_message_ids),
            input_content_hash=assessment.input_content_hash,
        )
        if existing_id is not None:
            return existing_id
        return await insert_exposure_in_session(
            session,
            child_user_id=child_user_id,
            target_version=target_version,
            assessment=assessment,
            judge_job=judge_job,
        )

    async def advance_processing_checkpoint(
        self,
        *,
        child_user_id: str,
        chat_id: str,
        processed_message_ids: list[str],
        analyzed_at: datetime,
        parent_should_know: bool | None = None,
    ) -> tuple[str, int]:
        async with self._session_factory() as session:
            try:
                outcome = await _advance_checkpoint_in_session(
                    session,
                    child_user_id=child_user_id,
                    chat_id=chat_id,
                    processed_message_ids=processed_message_ids,
                    analyzed_at=analyzed_at,
                    parent_should_know=parent_should_know,
                )
                await session.commit()
                return outcome
            except Exception:
                await session.rollback()
                raise

    async def drain_if_no_pending(
        self,
        child_user_id: str,
        chat_id: str,
        *,
        analyzed_at: datetime,
    ) -> bool:
        async with self._session_factory() as session:
            try:
                state = (
                    await session.execute(
                        select(GuardChatStateRow)
                        .where(
                            GuardChatStateRow.child_user_id == child_user_id,
                            GuardChatStateRow.chat_id == chat_id,
                        )
                        .with_for_update()
                    )
                ).scalar_one_or_none()
                if state is None:
                    await session.rollback()
                    return False
                remaining = int(
                    (
                        await session.execute(
                            select(func.count())
                            .select_from(MessageRow)
                            .where(
                                MessageRow.user_id == child_user_id,
                                MessageRow.chat_id == chat_id,
                                MessageRow.guard_processed_at.is_(None),
                            )
                        )
                    ).scalar_one()
                )
                if remaining > 0:
                    await session.rollback()
                    return False
                await session.execute(
                    update(GuardChatStateRow)
                    .where(
                        GuardChatStateRow.child_user_id == child_user_id,
                        GuardChatStateRow.chat_id == chat_id,
                    )
                    .values(
                        last_analyzed_version=state.activity_version,
                        last_analysis_at=analyzed_at,
                        pending_since=None,
                        next_analysis_at=None,
                        next_analysis_reason=None,
                        updated_at=analyzed_at,
                    )
                )
                await session.commit()
                return True
            except Exception:
                await session.rollback()
                raise

    async def commit_skipped_no_analyzable_content(
        self,
        *,
        child_user_id: str,
        chat_id: str,
        processed_message_ids: list[str],
        analyzed_at: datetime,
        observed_edited_at: Mapping[str, datetime | None] | None = None,
    ) -> BatchCommitOutcome:
        """Atomically mark a contentless batch as handled — no analysis.

        A batch whose entire pending selection has no analyzable content
        (empty/whitespace text, unsupported events with no text) is
        handled without invoking any analyzer: NO assessment rows, NO
        judge jobs and NO decision are persisted — only the processing
        checkpoint (mark the selected pendings with the rowcount
        validation, reschedule the remaining backlog or drain) advances,
        in ONE transaction (a failure rolls back the marking).
        Serialized by the per-(child, chat) advisory lock the worker
        holds across processing.
        """
        async with self._session_factory() as session:
            try:
                state = (
                    await session.execute(
                        select(GuardChatStateRow)
                        .where(
                            GuardChatStateRow.child_user_id == child_user_id,
                            GuardChatStateRow.chat_id == chat_id,
                        )
                        .with_for_update()
                    )
                ).scalar_one_or_none()
                if state is None:
                    await session.rollback()
                    return BatchCommitOutcome("missing", None, None, "missing", 0)
                # A contentless skip is not a semantic decision: the last
                # recorded parent_should_know is PRESERVED exactly (never
                # reset to null by handling contentless events) — a skip
                # following a positive assessment must not clear it.
                checkpoint_status, remaining = await _advance_checkpoint_in_session(
                    session,
                    child_user_id=child_user_id,
                    chat_id=chat_id,
                    processed_message_ids=processed_message_ids,
                    analyzed_at=analyzed_at,
                    parent_should_know=state.last_parent_should_know,
                    observed_edited_at=observed_edited_at,
                )
                await session.commit()
                return BatchCommitOutcome(
                    "skipped_no_analyzable_content",
                    None,
                    None,
                    checkpoint_status,
                    remaining,
                )
            except Exception:
                await session.rollback()
                raise

    async def commit_newsletter_outcome(
        self,
        *,
        child_user_id: str,
        chat_id: str,
        assessment: NewsletterAssessment,
        processed_message_ids: list[str],
        analyzed_at: datetime,
        judge_job: GuardJudgeJobPayload | None = None,
        parent_should_know: bool | None = None,
    ) -> NewsletterCommitOutcome:
        """Atomically persist one newsletter analysis-batch outcome.

        Mirrors :meth:`commit_batch_outcome` for the newsletter arm with
        the same invariants, reusing the shared checkpoint advancement and
        judge-outbox enqueue: the assessment, its judge job and the
        processing checkpoint persist in ONE transaction, so a failure
        anywhere rolls back everything and the retry starts clean.
        Retryable (media-deferral) batches insert neither a new row nor a
        new judge job when an assessment with the same window ids and
        content hash already exists.

        Serialized by the per-(child, chat) advisory lock the worker holds
        across analysis and persistence.
        """
        values = _newsletter_values(assessment)
        async with self._session_factory() as session:
            try:
                state = (
                    await session.execute(
                        select(GuardChatStateRow)
                        .where(
                            GuardChatStateRow.child_user_id == child_user_id,
                            GuardChatStateRow.chat_id == chat_id,
                        )
                        .with_for_update()
                    )
                ).scalar_one_or_none()
                if state is None:
                    await session.rollback()
                    return NewsletterCommitOutcome("missing", None, "missing", 0)
                retry_at_value = assessment.diagnostics.get("next_media_retry_at")
                if isinstance(retry_at_value, str):
                    retry_at_value = datetime.fromisoformat(retry_at_value)
                retry_at = retry_at_value
                retryable = assessment.diagnostics.get(
                    "retryable_media_evidence"
                ) is True and isinstance(retry_at, datetime)
                if retryable:
                    assert retry_at is not None
                    existing_id = await find_existing_newsletter_id(
                        session,
                        child_user_id=child_user_id,
                        chat_id=chat_id,
                        input_message_ids=list(assessment.input_message_ids),
                        input_content_hash=assessment.input_content_hash,
                    )
                    if existing_id is not None:
                        newsletter_id = existing_id
                    else:
                        newsletter_id = str(
                            (
                                await session.execute(
                                    pg_insert(GuardNewsletterAssessmentRow)
                                    .values(values)
                                    .returning(GuardNewsletterAssessmentRow.id)
                                )
                            ).scalar_one()
                        )
                        if judge_job is not None:
                            await self._enqueue_judge_job(
                                session,
                                child_user_id=child_user_id,
                                assessment_id=newsletter_id,
                                judge_job=judge_job,
                            )
                    await session.execute(
                        update(GuardChatStateRow)
                        .where(
                            GuardChatStateRow.child_user_id == child_user_id,
                            GuardChatStateRow.chat_id == chat_id,
                        )
                        .values(
                            next_analysis_at=retry_at,
                            next_analysis_reason="incomplete_media_evidence",
                            last_parent_should_know=assessment.parent_should_know,
                            last_analysis_at=analyzed_at,
                            updated_at=analyzed_at,
                        )
                    )
                    await session.commit()
                    return NewsletterCommitOutcome(
                        "deferred", newsletter_id, "skipped", 0
                    )
                newsletter_id = str(
                    (
                        await session.execute(
                            pg_insert(GuardNewsletterAssessmentRow)
                            .values(values)
                            .returning(GuardNewsletterAssessmentRow.id)
                        )
                    ).scalar_one()
                )
                if judge_job is not None:
                    await self._enqueue_judge_job(
                        session,
                        child_user_id=child_user_id,
                        assessment_id=newsletter_id,
                        judge_job=judge_job,
                    )
                checkpoint_status, remaining = await _advance_checkpoint_in_session(
                    session,
                    child_user_id=child_user_id,
                    chat_id=chat_id,
                    processed_message_ids=processed_message_ids,
                    analyzed_at=analyzed_at,
                    parent_should_know=parent_should_know,
                )
                await session.commit()
                return NewsletterCommitOutcome(
                    "committed", newsletter_id, checkpoint_status, remaining
                )
            except Exception:
                await session.rollback()
                raise

    async def get_newsletter(self, assessment_id: str) -> NewsletterAssessment | None:
        async with self._session_factory() as session:
            row = (
                await session.execute(
                    select(GuardNewsletterAssessmentRow).where(
                        GuardNewsletterAssessmentRow.id == assessment_id
                    )
                )
            ).scalar_one_or_none()
            return _to_newsletter_domain(row) if row is not None else None

    async def commit_newsletter_v2_outcome(
        self,
        *,
        child_user_id: str,
        chat_id: str,
        assessment: NewsletterAssessment | None,
        post_assessments: list[NewsletterPostAssessment],
        processed_message_ids: list[str],
        awaiting_retry_at: datetime | None,
        analyzed_at: datetime,
        judge_job: GuardJudgeJobPayload | None = None,
        parent_should_know: bool | None = None,
    ) -> NewsletterV2CommitOutcome:
        """Atomically persist one Newsletter V2 window outcome.

        Per-post results, the aggregated window assessment (when the
        run has one), its judge outbox job, the processing checkpoint
        (completed posts only — awaiting-evidence posts stay pending)
        and the awaiting-evidence reschedule persist in ONE
        transaction; a failure anywhere rolls back everything and the
        retry starts clean.
        """
        async with self._session_factory() as session:
            try:
                state = (
                    await session.execute(
                        select(GuardChatStateRow)
                        .where(
                            GuardChatStateRow.child_user_id == child_user_id,
                            GuardChatStateRow.chat_id == chat_id,
                        )
                        .with_for_update()
                    )
                ).scalar_one_or_none()
                if state is None:
                    await session.rollback()
                    return NewsletterV2CommitOutcome("missing", None, "missing", 0)
                for post in post_assessments:
                    await _upsert_newsletter_v2_post_in_session(session, post)
                newsletter_id: str | None = None
                if assessment is not None:
                    newsletter_id = str(
                        (
                            await session.execute(
                                pg_insert(GuardNewsletterAssessmentRow)
                                .values(_newsletter_values(assessment))
                                .returning(GuardNewsletterAssessmentRow.id)
                            )
                        ).scalar_one()
                    )
                    if judge_job is not None:
                        await self._enqueue_judge_job(
                            session,
                            child_user_id=child_user_id,
                            assessment_id=newsletter_id,
                            judge_job=judge_job,
                        )
                if processed_message_ids:
                    checkpoint_status, remaining = await _advance_checkpoint_in_session(
                        session,
                        child_user_id=child_user_id,
                        chat_id=chat_id,
                        processed_message_ids=processed_message_ids,
                        analyzed_at=analyzed_at,
                        parent_should_know=parent_should_know,
                    )
                else:
                    checkpoint_status = "skipped"
                    remaining = sum(
                        1
                        for post in post_assessments
                        if post.post_state.value == "awaiting_evidence"
                    )
                if awaiting_retry_at is not None:
                    await session.execute(
                        update(GuardChatStateRow)
                        .where(
                            GuardChatStateRow.child_user_id == child_user_id,
                            GuardChatStateRow.chat_id == chat_id,
                        )
                        .values(
                            next_analysis_at=awaiting_retry_at,
                            next_analysis_reason="awaiting_evidence_retry",
                            last_parent_should_know=parent_should_know,
                            last_analysis_at=analyzed_at,
                            updated_at=analyzed_at,
                        )
                    )
                await session.commit()
                status = (
                    "committed" if processed_message_ids or assessment else "deferred"
                )
                return NewsletterV2CommitOutcome(
                    status, newsletter_id, checkpoint_status, remaining
                )
            except Exception:
                await session.rollback()
                raise


async def _validate_observed_revisions_in_session(
    session: AsyncSession,
    observed_edited_at: Mapping[str, datetime | None],
    processed_message_ids: set[str],
) -> None:
    """Context revision fence: every message the analysis consumed —
    the pending batch AND the previously-processed context window —
    must still carry the ``edited_at`` value the analysis read.

    Runs INSIDE the caller's transaction while the chat-state row lock
    is held: ``apply_edit`` takes the same state row lock before
    touching any message, so no edit can land between this validation
    and the commit — the fence is airtight without locking message rows
    (no new lock ordering, no new deadlocks). A message edited while
    the analysis was in flight makes the outcome obsolete and raises
    the distinct :class:`GuardAnalysisContextConflictError` (an
    EXPECTED concurrency conflict, never a technical failure): the
    transaction rolls back — no assessment rows, no judge jobs, no
    notifications — and the retry re-analyzes with the updated context
    on the schedule the edit itself re-armed. A vanished observed row
    is also a conflict (conservative: the retry re-reads the window).
    ``processed_message_ids`` is accepted for signature parity with the
    in-memory mirror; the validation covers pendings and context alike
    so an edited PENDING is attributed to the conflict error here
    (the conditional marking below remains as defense in depth).
    """
    del processed_message_ids
    if not observed_edited_at:
        return
    observed_ids = list(observed_edited_at)
    rows = (
        await session.execute(
            select(MessageRow.id, MessageRow.edited_at).where(
                MessageRow.id.in_(observed_ids)
            )
        )
    ).all()
    current_edited_at = {str(row.id): row.edited_at for row in rows}
    if len(rows) != len(observed_ids):
        raise GuardAnalysisContextConflictError(
            "a message of the analysis context no longer exists while "
            "the analysis batch was in flight"
        )
    for message_id in observed_ids:
        if current_edited_at.get(message_id) != observed_edited_at.get(message_id):
            raise GuardAnalysisContextConflictError(
                f"message {message_id} of the analysis context was edited "
                "while the analysis batch was in flight"
            )


async def _advance_checkpoint_in_session(
    session: AsyncSession,
    *,
    child_user_id: str,
    chat_id: str,
    processed_message_ids: list[str],
    analyzed_at: datetime,
    parent_should_know: bool | None = None,
    observed_edited_at: Mapping[str, datetime | None] | None = None,
) -> tuple[str, int]:
    """Mark the selected pendings processed and reschedule or drain, inside
    the caller's transaction (no commit — the caller owns the transaction).

    Edit fence: when ``observed_edited_at`` carries the per-message
    ``edited_at`` values the analysis READ with the batch (the pending
    selection AND the previously-processed context window), a message is
    marked processed only if its CURRENT ``edited_at`` still equals the
    observed value — a message edited after the analysis read it fails
    the validation (GuardAnalysisContextConflictError for an edited or
    vanished message, GuardProcessingIntegrityError for any other
    marking shortfall), rolling the whole outcome back so the retry
    re-analyzes the edited content. An edit is never incorrectly
    checkpointed as analyzed; normal message ingestion never touches
    ``edited_at`` and stays unaffected."""
    state = (
        await session.execute(
            select(GuardChatStateRow)
            .where(
                GuardChatStateRow.child_user_id == child_user_id,
                GuardChatStateRow.chat_id == chat_id,
            )
            .with_for_update()
        )
    ).scalar_one_or_none()
    if state is None:
        return "missing", 0
    if observed_edited_at is not None:
        await _validate_observed_revisions_in_session(
            session, observed_edited_at, set(processed_message_ids)
        )
    if observed_edited_at is None:
        marked = cast(
            CursorResult[Any],
            await session.execute(
                update(MessageRow)
                .where(
                    MessageRow.id.in_(processed_message_ids),
                    MessageRow.guard_processed_at.is_(None),
                )
                .values(guard_processed_at=analyzed_at)
            ),
        ).rowcount
    else:
        # Edit fence: per-message conditional marking — the CURRENT
        # edited_at must equal the observed value (IS NOT DISTINCT FROM
        # covers the NULL/NULL case).
        marked = 0
        for message_id in processed_message_ids:
            marked += cast(
                CursorResult[Any],
                await session.execute(
                    update(MessageRow)
                    .where(
                        MessageRow.id == message_id,
                        MessageRow.guard_processed_at.is_(None),
                        MessageRow.edited_at.is_not_distinct_from(
                            observed_edited_at.get(message_id)
                        ),
                    )
                    .values(guard_processed_at=analyzed_at)
                ),
            ).rowcount
    if marked != len(processed_message_ids):
        raise GuardProcessingIntegrityError(
            f"expected to mark {len(processed_message_ids)} messages for "
            f"{child_user_id}/{chat_id} but marked {marked}"
        )
    remaining = int(
        (
            await session.execute(
                select(func.count())
                .select_from(MessageRow)
                .where(
                    MessageRow.user_id == child_user_id,
                    MessageRow.chat_id == chat_id,
                    MessageRow.guard_processed_at.is_(None),
                )
            )
        ).scalar_one()
    )
    if remaining > 0:
        await session.execute(
            update(GuardChatStateRow)
            .where(
                GuardChatStateRow.child_user_id == child_user_id,
                GuardChatStateRow.chat_id == chat_id,
            )
            .values(
                next_analysis_at=analyzed_at,
                next_analysis_reason="bounded_batch_backlog",
                last_parent_should_know=parent_should_know,
                last_analysis_at=analyzed_at,
                updated_at=analyzed_at,
            )
        )
    else:
        await session.execute(
            update(GuardChatStateRow)
            .where(
                GuardChatStateRow.child_user_id == child_user_id,
                GuardChatStateRow.chat_id == chat_id,
            )
            .values(
                last_analyzed_version=state.activity_version,
                last_parent_should_know=parent_should_know,
                last_analysis_at=analyzed_at,
                pending_since=None,
                next_analysis_at=None,
                next_analysis_reason=None,
                updated_at=analyzed_at,
            )
        )
    return ("scheduled" if remaining > 0 else "drained"), remaining


async def find_existing_simple_id(
    session: AsyncSession,
    *,
    child_user_id: str,
    chat_id: str,
    input_message_ids: list[str],
    input_content_hash: str | None,
) -> str | None:
    """The most recent Security assessment of exactly this content, if any.

    Used by the atomic batch commit to keep media-deferral retries
    idempotent: an unchanged assessment (same window ids and content hash)
    generates no new row and no new judge job, while a materially changed
    assessment (grown window or completed enrichment) hashes differently
    and is treated as new.
    """
    if input_content_hash is None:
        return None
    row_id = (
        await session.execute(
            select(GuardSimpleAssessmentRow.id)
            .where(
                GuardSimpleAssessmentRow.child_user_id == child_user_id,
                GuardSimpleAssessmentRow.chat_id == chat_id,
                GuardSimpleAssessmentRow.input_message_ids == input_message_ids,
                GuardSimpleAssessmentRow.input_content_hash == input_content_hash,
            )
            .order_by(GuardSimpleAssessmentRow.created_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    return str(row_id) if row_id is not None else None


async def find_existing_newsletter_id(
    session: AsyncSession,
    *,
    child_user_id: str,
    chat_id: str,
    input_message_ids: list[str],
    input_content_hash: str | None,
) -> str | None:
    """The most recent Newsletter assessment of exactly this content, if any.

    Same idempotent media-deferral semantics as
    :func:`find_existing_simple_id`, for the newsletter arm.
    """
    if input_content_hash is None:
        return None
    row_id = (
        await session.execute(
            select(GuardNewsletterAssessmentRow.id)
            .where(
                GuardNewsletterAssessmentRow.child_user_id == child_user_id,
                GuardNewsletterAssessmentRow.chat_id == chat_id,
                GuardNewsletterAssessmentRow.input_message_ids == input_message_ids,
                GuardNewsletterAssessmentRow.input_content_hash == input_content_hash,
            )
            .order_by(GuardNewsletterAssessmentRow.created_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    return str(row_id) if row_id is not None else None


def _json_safe_diagnostics(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, dict):
        return {key: _json_safe_diagnostics(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_json_safe_diagnostics(item) for item in value]
    if isinstance(value, tuple):
        return [_json_safe_diagnostics(item) for item in value]
    return value


def _to_domain(row: GuardSimpleAssessmentRow) -> SafetyAssessment:
    return SafetyAssessment(
        id=str(row.id),
        child_user_id=str(row.child_user_id),
        connection_id=str(row.connection_id),
        chat_id=row.chat_id,
        chat_type=row.chat_type,
        chat_name=row.chat_name,
        timezone=row.timezone,
        window_start=row.window_start,
        window_end=row.window_end,
        parent_should_know=row.parent_should_know,
        child_role=ChildRole(row.child_role),
        category=SecurityCategory(row.category) if row.category else None,
        summary=row.summary,
        reason=row.reason,
        evidence_message_ids=tuple(row.evidence_message_ids),
        input_message_ids=tuple(row.input_message_ids or ()),
        input_content_hash=row.input_content_hash,
        model=row.model,
        prompt_version=row.prompt_version,
        analyzer_version=row.analyzer_version,
        truncated=row.truncated,
        omitted_message_count=row.omitted_message_count,
        identity_verified=row.identity_verified,
        identity_reason=row.identity_reason,
        diagnostics=row.diagnostics or {},
        created_at=row.created_at,
        first_detected_at=row.first_detected_at,
        last_evidence_at=row.last_evidence_at,
        resolved_at=row.resolved_at,
        resolved_by=row.resolved_by,
    )


async def _upsert_newsletter_v2_post_in_session(
    session: AsyncSession, post: NewsletterPostAssessment
) -> None:
    """Upsert one per-post V2 result inside the caller's transaction."""
    from echo_v2.persistence.postgres_newsletter_v2 import _post_values

    values = _post_values(post)
    await session.execute(
        pg_insert(NewsletterPostAssessmentRow)
        .values(**values)
        .on_conflict_do_update(
            constraint="uq_newsletter_posts_child_chat_message",
            set_={
                column: values[column]
                for column in values
                if column
                not in ("child_user_id", "chat_id", "message_id", "created_at")
            },
        )
    )


def _newsletter_values(assessment: NewsletterAssessment) -> dict[str, Any]:
    values: dict[str, Any] = {
        "child_user_id": assessment.child_user_id,
        "connection_id": assessment.connection_id,
        "chat_id": assessment.chat_id,
        "chat_type": assessment.chat_type,
        "chat_name": assessment.chat_name,
        "timezone": assessment.timezone,
        "window_start": assessment.window_start,
        "window_end": assessment.window_end,
        "parent_should_know": assessment.parent_should_know,
        "category": assessment.category.value if assessment.category else None,
        "summary": assessment.summary,
        "reason": assessment.reason,
        "evidence_message_ids": list(assessment.evidence_message_ids),
        "input_message_ids": list(assessment.input_message_ids),
        "input_content_hash": assessment.input_content_hash,
        "model": assessment.model,
        "prompt_version": assessment.prompt_version,
        "analyzer_version": assessment.analyzer_version,
        "truncated": assessment.truncated,
        "omitted_message_count": assessment.omitted_message_count,
        "diagnostics": _json_safe_diagnostics(assessment.diagnostics),
        "created_at": assessment.created_at or datetime.now(timezone.utc),
        "first_detected_at": assessment.first_detected_at,
        "last_evidence_at": assessment.last_evidence_at,
    }
    if assessment.id is not None:
        values["id"] = assessment.id
    return values


def _to_newsletter_domain(row: GuardNewsletterAssessmentRow) -> NewsletterAssessment:
    return NewsletterAssessment(
        id=str(row.id),
        child_user_id=str(row.child_user_id),
        connection_id=str(row.connection_id),
        chat_id=row.chat_id,
        chat_type=row.chat_type,
        chat_name=row.chat_name,
        timezone=row.timezone,
        window_start=row.window_start,
        window_end=row.window_end,
        parent_should_know=row.parent_should_know,
        category=NewsletterCategory(row.category) if row.category else None,
        summary=row.summary,
        reason=row.reason,
        evidence_message_ids=tuple(row.evidence_message_ids),
        input_message_ids=tuple(row.input_message_ids or ()),
        input_content_hash=row.input_content_hash,
        model=row.model,
        prompt_version=row.prompt_version,
        analyzer_version=row.analyzer_version,
        truncated=row.truncated,
        omitted_message_count=row.omitted_message_count,
        diagnostics=row.diagnostics or {},
        created_at=row.created_at,
        first_detected_at=row.first_detected_at,
        last_evidence_at=row.last_evidence_at,
    )


__all__ = ["PostgresGuardSimpleAssessmentRepository"]
