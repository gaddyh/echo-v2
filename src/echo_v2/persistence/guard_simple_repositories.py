"""Persistence contracts for isolated Baseline B assessment history."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Protocol, runtime_checkable

from echo_v2.domain.guard import GuardChatState
from echo_v2.domain.guard_exposure import ExposureAssessment
from echo_v2.domain.guard_judge_evaluation import GuardJudgeJobPayload
from echo_v2.domain.guard_newsletter import NewsletterAssessment
from echo_v2.domain.guard_simple import SafetyAssessment
from echo_v2.domain.newsletter_v2 import NewsletterPostAssessment
from echo_v2.persistence.chat_repositories import InMemoryMessageRepository
from echo_v2.persistence.guard_repositories import GuardChatStateRepository
from echo_v2.persistence.parent_attention_delivery import (
    ParentAttentionDeliveryOutcomeRepository,
)
from echo_v2.services.guard_taxonomy import GuardDecision

if TYPE_CHECKING:
    # Imported lazily to avoid the circular import with
    # guard_exposure_repositories (which imports GuardJudgeJobEnqueuer).
    from echo_v2.persistence.guard_exposure_repositories import (
        InMemoryGuardExposureAssessmentRepository,
    )


class GuardProcessingIntegrityError(RuntimeError):
    """Fewer messages were marked processed than were selected for the batch."""


class GuardAnalysisContextConflictError(GuardProcessingIntegrityError):
    """A message revision changed while its analysis batch was in flight.

    An EXPECTED concurrency conflict (a concurrent edit application
    rewrote a message the analysis had already consumed — pending or
    previously-processed context alike), not a technical failure: the
    commit rejects the obsolete outcome atomically (nothing persisted,
    no notifications, no judge jobs) and the retry re-analyzes with the
    updated context on the schedule the edit itself re-armed. The worker
    records it as a distinct operational event, never as a failure.
    """


@dataclass(frozen=True)
class BatchCommitOutcome:
    """The result of atomically persisting one analysis-batch outcome."""

    status: str
    security_assessment_id: str | None
    exposure_assessment_id: str | None
    checkpoint_status: str
    remaining_pending: int


@dataclass(frozen=True)
class NewsletterCommitOutcome:
    """The result of atomically persisting one newsletter batch outcome."""

    status: str
    newsletter_assessment_id: str | None
    checkpoint_status: str
    remaining_pending: int


@dataclass(frozen=True)
class NewsletterV2CommitOutcome:
    """The result of atomically persisting one Newsletter V2 window.

    Per-post results, the aggregated window assessment (when the run
    completed posts), its judge outbox job, the processing checkpoint
    (completed posts only) and the awaiting-evidence reschedule all
    persist in ONE transaction.
    """

    status: str
    newsletter_assessment_id: str | None
    checkpoint_status: str
    remaining_pending: int


@runtime_checkable
class GuardSimpleAssessmentCommitRepository(Protocol):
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
        """Atomically persist one analysis-batch outcome.

        Committed batches persist both required assessments, their judge
        outbox jobs (including the per-situation Cognitive Judge jobs when
        supplied) and the processing checkpoint (mark + reschedule/drain)
        in a single transaction — a failure anywhere rolls back everything,
        so a retry starts clean and cannot duplicate assessments or judge
        jobs. Retryable (media-deferral) batches insert neither a new row
        nor a new judge job when an assessment with the same window ids and
        content hash already exists; a materially changed assessment gets a
        new immutable row and a fresh judgment.
        """
        ...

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
        validation, reschedule or drain) advances, in one transaction.
        """
        ...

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

        Same invariants as ``commit_batch_outcome`` for the newsletter arm:
        the assessment, its judge outbox job and the processing checkpoint
        persist in one transaction; retryable (media-deferral) batches are
        idempotent on unchanged window ids and content hash.
        """
        ...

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

        Per-post results, the aggregated window assessment (when the run
        has one), its judge job and the processing checkpoint persist in a
        single transaction. Only completed posts are marked Guard-
        processed; awaiting-evidence posts stay pending and reschedule
        the chat to ``awaiting_retry_at`` (bounded evidence retry). A
        failure anywhere rolls back everything, so a retry starts clean
        and can neither duplicate assessments nor lose retry states.
        """
        ...

    async def advance_processing_checkpoint(
        self,
        *,
        child_user_id: str,
        chat_id: str,
        processed_message_ids: list[str],
        analyzed_at: datetime,
        parent_should_know: bool | None = None,
    ) -> tuple[str, int]:
        """Mark the selected messages processed and reschedule or drain.

        Validates that the number of newly marked messages equals
        ``len(processed_message_ids)`` — a mismatch raises
        :class:`GuardProcessingIntegrityError` and leaves nothing marked.
        Returns ``(status, remaining_pending)`` where status is
        ``"scheduled"`` (backlog remains, next run is due now),
        ``"drained"`` (no pending remains) or ``"missing"`` (no chat state).
        """
        ...

    async def drain_if_no_pending(
        self,
        child_user_id: str,
        chat_id: str,
        *,
        analyzed_at: datetime,
    ) -> bool:
        """Clear the schedule only when no pending messages remain at all."""
        ...


class GuardJudgeJobEnqueuer(Protocol):
    async def enqueue(
        self,
        *,
        child_user_id: str,
        assessment_id: str,
        payload: GuardJudgeJobPayload,
    ) -> None: ...


class GuardSimpleAssessmentRepository(Protocol):
    async def save(self, assessment: SafetyAssessment) -> str: ...

    async def get(self, assessment_id: str) -> SafetyAssessment | None: ...

    async def list_for_chat(
        self, *, child_user_id: str, chat_id: str, limit: int = 100
    ) -> list[SafetyAssessment]: ...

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
    ) -> list[SafetyAssessment]: ...

    async def count_for_children(
        self,
        *,
        child_user_ids: list[str],
        created_after: datetime | None = None,
        created_before: datetime | None = None,
        chat_id: str | None = None,
        chat_name: str | None = None,
        decision: str | None = None,
    ) -> dict[str, int]: ...

    async def resolve(
        self,
        *,
        assessment_id: str,
        resolved_by: str,
        resolved_at: datetime | None = None,
    ) -> bool: ...


class InMemoryGuardSimpleAssessmentRepository:
    def __init__(self) -> None:
        self.assessments: list[SafetyAssessment] = []

    async def get(self, assessment_id: str) -> SafetyAssessment | None:
        return next(
            (
                assessment
                for assessment in self.assessments
                if assessment.id == assessment_id
            ),
            None,
        )

    async def save(self, assessment: SafetyAssessment) -> str:
        assessment_id = assessment.id or f"guard-simple-{len(self.assessments) + 1}"
        saved = replace(
            assessment,
            id=assessment_id,
            created_at=assessment.created_at or datetime.now(timezone.utc),
        )
        self.assessments.append(saved)
        return assessment_id

    async def list_for_chat(
        self, *, child_user_id: str, chat_id: str, limit: int = 100
    ) -> list[SafetyAssessment]:
        rows = [
            assessment
            for assessment in self.assessments
            if assessment.child_user_id == child_user_id
            and assessment.chat_id == chat_id
        ]
        rows.sort(
            key=lambda item: (
                item.created_at or datetime.min.replace(tzinfo=timezone.utc)
            )
        )
        return rows[-max(0, limit) :]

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
        allowed = set(child_user_ids)
        rows = [
            assessment
            for assessment in self.assessments
            if assessment.child_user_id in allowed
            and (
                created_after is None
                or (assessment.created_at or datetime.min.replace(tzinfo=timezone.utc))
                >= created_after
            )
            and (
                created_before is None
                or (assessment.created_at or datetime.max.replace(tzinfo=timezone.utc))
                < created_before
            )
            and (chat_id is None or assessment.chat_id == chat_id)
            and _matches_chat_name(assessment.chat_name, chat_name)
            and _matches_decision(assessment, decision)
        ]
        rows.sort(
            key=lambda item: (
                item.created_at or datetime.min.replace(tzinfo=timezone.utc),
                item.id or "",
            ),
            reverse=True,
        )
        if before is not None:
            rows = [
                item
                for item in rows
                if (
                    item.created_at or datetime.min.replace(tzinfo=timezone.utc),
                    item.id or "",
                )
                < before
            ]
        return rows[: max(0, limit)]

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
        allowed = set(child_user_ids)
        rows = [
            assessment
            for assessment in self.assessments
            if assessment.child_user_id in allowed
            and (
                created_after is None
                or (assessment.created_at or datetime.min.replace(tzinfo=timezone.utc))
                >= created_after
            )
            and (
                created_before is None
                or (assessment.created_at or datetime.max.replace(tzinfo=timezone.utc))
                < created_before
            )
            and (chat_id is None or assessment.chat_id == chat_id)
            and _matches_chat_name(assessment.chat_name, chat_name)
            and _matches_decision(assessment, decision)
        ]
        return {
            "analyzed": len(rows),
            "yes": sum(assessment.parent_should_know is True for assessment in rows),
            "no": sum(assessment.parent_should_know is False for assessment in rows),
            "unknown": sum(
                assessment.parent_should_know is None for assessment in rows
            ),
        }

    async def resolve(
        self,
        *,
        assessment_id: str,
        resolved_by: str,
        resolved_at: datetime | None = None,
    ) -> bool:
        for index, assessment in enumerate(self.assessments):
            if assessment.id == assessment_id:
                self.assessments[index] = replace(
                    assessment,
                    resolved_at=resolved_at or datetime.now(timezone.utc),
                    resolved_by=resolved_by,
                )
                return True
        return False


class InMemoryGuardSimpleAssessmentCommitRepository:
    def __init__(
        self,
        state_repo: GuardChatStateRepository,
        assessment_repo: InMemoryGuardSimpleAssessmentRepository,
        outcome_repo: ParentAttentionDeliveryOutcomeRepository | None = None,
        judge_evaluations: GuardJudgeJobEnqueuer | None = None,
        messages: InMemoryMessageRepository | None = None,
        exposure_assessments: InMemoryGuardExposureAssessmentRepository | None = None,
    ) -> None:
        self._state = state_repo
        self._assessments = assessment_repo
        self._outcomes = outcome_repo
        self._judge_evaluations = judge_evaluations
        self._messages = messages
        self._exposure_assessments = exposure_assessments
        self.newsletter_assessments: list[NewsletterAssessment] = []
        self.newsletter_v2_posts: list[NewsletterPostAssessment] = []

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
        state: GuardChatState | None = await self._state.get(child_user_id, chat_id)
        if state is None:
            return BatchCommitOutcome("missing", None, None, "missing", 0)
        # Context revision fence BEFORE any persistence path (including
        # the media-deferral branch): a message edited while the analysis
        # was in flight makes the whole outcome obsolete — nothing is
        # persisted, no judge jobs are enqueued, and the distinct
        # conflict error lets the worker retry with the updated context.
        self._validate_observed_revisions(
            observed_edited_at, set(processed_message_ids)
        )
        exposure_id: str | None = None
        retry_at_value = assessment.diagnostics.get("next_media_retry_at")
        if isinstance(retry_at_value, str):
            retry_at_value = datetime.fromisoformat(retry_at_value)
        retry_at = retry_at_value
        retryable = assessment.diagnostics.get(
            "retryable_media_evidence"
        ) is True and isinstance(retry_at, datetime)
        if retryable:
            assert retry_at is not None
            # Unchanged retries persist no new rows and no new judge jobs.
            existing = self._existing_security(child_user_id, chat_id, assessment)
            assessment_id = (
                existing
                if existing is not None
                else await self._assessments.save(assessment)
            )
            if exposure_assessment is not None:
                if self._exposure_assessments is None:
                    raise RuntimeError(
                        "Exposure assessment provided without an exposure repository"
                    )
                existing_exposure = next(
                    (
                        row
                        for row in reversed(self._exposure_assessments.assessments)
                        if row.child_user_id == child_user_id
                        and row.chat_id == chat_id
                        and row.input_message_ids
                        == exposure_assessment.input_message_ids
                        and row.input_content_hash
                        == exposure_assessment.input_content_hash
                    ),
                    None,
                )
                exposure_id = (
                    existing_exposure.id
                    if existing_exposure is not None
                    and existing_exposure.id is not None
                    else await self._exposure_assessments.save(exposure_assessment)
                )
            deferred = await self._state.defer_analysis(
                child_user_id,
                chat_id,
                state.activity_version,
                retry_at=retry_at,
                reason="incomplete_media_evidence",
                analyzed_at=analyzed_at,
            )
            status = "deferred" if deferred else "stale"
            return BatchCommitOutcome(status, assessment_id, exposure_id, "skipped", 0)
        # Emulate the Postgres single-transaction rollback: snapshot the
        # in-memory stores so a failure anywhere restores the whole batch.
        assessments_before = list(self._assessments.assessments)
        exposure_before = (
            list(self._exposure_assessments.assessments)
            if self._exposure_assessments is not None
            else None
        )
        try:
            assessment_id = await self._assessments.save(assessment)
            if exposure_assessment is not None:
                if self._exposure_assessments is None:
                    raise RuntimeError(
                        "Exposure assessment provided without an exposure repository"
                    )
                exposure_id = await self._exposure_assessments.save(exposure_assessment)
            if judge_job is not None and self._judge_evaluations is not None:
                await self._judge_evaluations.enqueue(
                    child_user_id=child_user_id,
                    assessment_id=assessment_id,
                    payload=judge_job,
                )
            for cognitive_job in cognitive_judge_jobs or []:
                if self._judge_evaluations is not None:
                    await self._judge_evaluations.enqueue(
                        child_user_id=child_user_id,
                        assessment_id=assessment_id,
                        payload=cognitive_job,
                    )
            if (
                exposure_judge_job is not None
                and exposure_id is not None
                and self._judge_evaluations is not None
            ):
                await self._judge_evaluations.enqueue(
                    child_user_id=child_user_id,
                    assessment_id=exposure_id,
                    payload=exposure_judge_job,
                )
            checkpoint_status, remaining = await self.advance_processing_checkpoint(
                child_user_id=child_user_id,
                chat_id=chat_id,
                processed_message_ids=processed_message_ids,
                analyzed_at=analyzed_at,
                parent_should_know=parent_should_know,
                observed_edited_at=observed_edited_at,
            )
        except Exception:
            self._assessments.assessments[:] = assessments_before
            if exposure_before is not None and self._exposure_assessments is not None:
                self._exposure_assessments.assessments[:] = exposure_before
            raise
        return BatchCommitOutcome(
            "committed", assessment_id, exposure_id, checkpoint_status, remaining
        )

    def _existing_security(
        self, child_user_id: str, chat_id: str, assessment: SafetyAssessment
    ) -> str | None:
        for row in reversed(self._assessments.assessments):
            if (
                row.child_user_id == child_user_id
                and row.chat_id == chat_id
                and row.input_message_ids == assessment.input_message_ids
                and row.input_content_hash == assessment.input_content_hash
                and row.id is not None
            ):
                return row.id
        return None

    async def commit_skipped_no_analyzable_content(
        self,
        *,
        child_user_id: str,
        chat_id: str,
        processed_message_ids: list[str],
        analyzed_at: datetime,
        observed_edited_at: Mapping[str, datetime | None] | None = None,
    ) -> BatchCommitOutcome:
        """Mark the contentless selection handled; no analysis, no rows.

        Mirrors the Postgres single-transaction semantics: the marking
        count must equal the selection (integrity error otherwise) and
        the checkpoint reschedules a remaining backlog or drains.
        """
        state: GuardChatState | None = await self._state.get(child_user_id, chat_id)
        if state is None:
            return BatchCommitOutcome("missing", None, None, "missing", 0)
        if self._messages is None:
            raise RuntimeError(
                "contentless skip commit requires the message repository"
            )
        self._validate_observed_revisions(
            observed_edited_at, set(processed_message_ids)
        )
        if observed_edited_at is not None:
            # Edit fence (see advance_processing_checkpoint): a message
            # edited after the selection was read is not marked.
            current_edited_at = {
                message.id: message.edited_at
                for message in self._messages._messages.values()
            }
            fenced = [
                message_id
                for message_id in processed_message_ids
                if current_edited_at.get(message_id)
                == observed_edited_at.get(message_id)
            ]
        else:
            fenced = list(processed_message_ids)
        marked = await self._messages.mark_guard_processed(
            fenced, processed_at=analyzed_at
        )
        if marked != len(processed_message_ids):
            raise GuardProcessingIntegrityError(
                f"expected to mark {len(processed_message_ids)} messages for "
                f"{child_user_id}/{chat_id} but marked {marked}"
            )
        remaining = await self._messages.count_pending_for_guard(
            user_id=child_user_id, chat_id=chat_id
        )
        if remaining > 0:
            deferred = await self._state.defer_analysis(
                child_user_id,
                chat_id,
                state.activity_version,
                retry_at=analyzed_at,
                reason="bounded_batch_backlog",
                analyzed_at=analyzed_at,
            )
            checkpoint = "rescheduled" if deferred else "stale"
        else:
            # A contentless skip is not a semantic decision: the last
            # recorded parent_should_know and decision are PRESERVED
            # exactly (never reset to null/NONE by handling contentless
            # events).
            drained = await self._state.mark_processed(
                child_user_id,
                chat_id,
                state.activity_version,
                decision=state.last_decision,
                analyzed_at=analyzed_at,
                parent_should_know=state.last_parent_should_know,
            )
            checkpoint = "drained" if drained else "stale"
        return BatchCommitOutcome(
            "skipped_no_analyzable_content", None, None, checkpoint, remaining
        )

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
        state: GuardChatState | None = await self._state.get(child_user_id, chat_id)
        if state is None:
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
            existing = self._existing_newsletter(child_user_id, chat_id, assessment)
            if existing is not None:
                return NewsletterCommitOutcome("deferred", existing, "skipped", 0)
            newsletter_id = await self._save_newsletter(assessment)
            deferred = await self._state.defer_analysis(
                child_user_id,
                chat_id,
                state.activity_version,
                retry_at=retry_at,
                reason="incomplete_media_evidence",
                analyzed_at=analyzed_at,
            )
            status = "deferred" if deferred else "stale"
            return NewsletterCommitOutcome(status, newsletter_id, "skipped", 0)
        before = list(self.newsletter_assessments)
        try:
            newsletter_id = await self._save_newsletter(assessment)
            if judge_job is not None and self._judge_evaluations is not None:
                await self._judge_evaluations.enqueue(
                    child_user_id=child_user_id,
                    assessment_id=newsletter_id,
                    payload=judge_job,
                )
            checkpoint_status, remaining = await self.advance_processing_checkpoint(
                child_user_id=child_user_id,
                chat_id=chat_id,
                processed_message_ids=processed_message_ids,
                analyzed_at=analyzed_at,
                parent_should_know=parent_should_know,
            )
        except Exception:
            self.newsletter_assessments[:] = before
            raise
        return NewsletterCommitOutcome(
            "committed", newsletter_id, checkpoint_status, remaining
        )

    async def get_newsletter(self, assessment_id: str) -> NewsletterAssessment | None:
        return next(
            (
                assessment
                for assessment in self.newsletter_assessments
                if assessment.id == assessment_id
            ),
            None,
        )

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
        state: GuardChatState | None = await self._state.get(child_user_id, chat_id)
        if state is None:
            return NewsletterV2CommitOutcome("missing", None, "missing", 0)
        posts_before = list(self.newsletter_v2_posts)
        assessments_before = list(self.newsletter_assessments)
        try:
            new_keys = {
                (post.child_user_id, post.chat_id, post.message_id)
                for post in post_assessments
            }
            kept = [
                post
                for post in self.newsletter_v2_posts
                if (post.child_user_id, post.chat_id, post.message_id) not in new_keys
            ]
            self.newsletter_v2_posts = kept + list(post_assessments)
            newsletter_id: str | None = None
            if assessment is not None:
                newsletter_id = await self._save_newsletter(assessment)
                if judge_job is not None and self._judge_evaluations is not None:
                    await self._judge_evaluations.enqueue(
                        child_user_id=child_user_id,
                        assessment_id=newsletter_id,
                        payload=judge_job,
                    )
            if processed_message_ids:
                (
                    checkpoint_status,
                    remaining,
                ) = await self.advance_processing_checkpoint(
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
                deferred = await self._state.defer_analysis(
                    child_user_id,
                    chat_id,
                    state.activity_version,
                    retry_at=awaiting_retry_at,
                    reason="awaiting_evidence_retry",
                    analyzed_at=analyzed_at,
                )
                if not deferred:
                    return NewsletterV2CommitOutcome(
                        "stale", newsletter_id, checkpoint_status, remaining
                    )
        except Exception:
            self.newsletter_assessments[:] = assessments_before
            self.newsletter_v2_posts = posts_before
            raise
        status = "committed" if processed_message_ids or assessment else "deferred"
        return NewsletterV2CommitOutcome(
            status, newsletter_id, checkpoint_status, remaining
        )

    def _existing_newsletter(
        self, child_user_id: str, chat_id: str, assessment: NewsletterAssessment
    ) -> str | None:
        for row in reversed(self.newsletter_assessments):
            if (
                row.child_user_id == child_user_id
                and row.chat_id == chat_id
                and row.input_message_ids == assessment.input_message_ids
                and row.input_content_hash == assessment.input_content_hash
                and row.id is not None
            ):
                return row.id
        return None

    async def _save_newsletter(self, assessment: NewsletterAssessment) -> str:
        newsletter_id = (
            assessment.id or f"guard-newsletter-{len(self.newsletter_assessments) + 1}"
        )
        self.newsletter_assessments.append(
            replace(
                assessment,
                id=newsletter_id,
                created_at=assessment.created_at or datetime.now(timezone.utc),
            )
        )
        return newsletter_id

    def _validate_observed_revisions(
        self,
        observed_edited_at: Mapping[str, datetime | None] | None,
        processed_message_ids: set[str],
    ) -> None:
        """Context revision fence (in-memory mirror of the Postgres check).

        Every message the analysis consumed — the pending batch AND the
        previously-processed context window — must still carry the
        ``edited_at`` value the analysis read: a message edited while the
        analysis was in flight makes the outcome obsolete and raises the
        distinct context-conflict error (the caller's rollback discards
        the whole outcome; nothing is persisted and the retry re-analyzes
        the edited content). The validation covers pendings and context
        alike so an edited PENDING is attributed to the conflict error
        (an expected concurrency conflict, never a technical failure); a
        missing row is also a conflict (conservative: the retry re-reads
        the window).
        """
        del processed_message_ids
        if observed_edited_at is None or self._messages is None:
            return
        current_edited_at = {
            message.id: message.edited_at
            for message in self._messages._messages.values()
        }
        for message_id, observed in observed_edited_at.items():
            if current_edited_at.get(message_id) != observed:
                raise GuardAnalysisContextConflictError(
                    f"message {message_id} of the analysis context was edited "
                    "or no longer matches while the analysis batch was in flight"
                )

    async def advance_processing_checkpoint(
        self,
        *,
        child_user_id: str,
        chat_id: str,
        processed_message_ids: list[str],
        analyzed_at: datetime,
        parent_should_know: bool | None = None,
        observed_edited_at: Mapping[str, datetime | None] | None = None,
    ) -> tuple[str, int]:
        state: GuardChatState | None = await self._state.get(child_user_id, chat_id)
        if state is None:
            return "missing", 0
        if self._messages is None:
            committed = await self._state.mark_processed(
                child_user_id,
                chat_id,
                state.activity_version,
                decision=GuardDecision.NONE,
                analyzed_at=analyzed_at,
                parent_should_know=parent_should_know,
            )
            if not committed:
                return "missing", 0
            return "drained", 0
        # Test double: snapshot the processing markers so an integrity failure
        # can emulate the Postgres transactional rollback.
        markers_before = dict(self._messages._guard_processed)
        self._validate_observed_revisions(
            observed_edited_at, set(processed_message_ids)
        )
        if observed_edited_at is not None:
            # Edit fence: a message whose CURRENT edited_at no longer
            # equals the observed value was edited after the analysis
            # read it — it must NOT be marked processed (the rowcount
            # validation fails and the batch is retried with the
            # edited content).
            current_edited_at = {
                message.id: message.edited_at
                for message in self._messages._messages.values()
            }
            fenced = [
                message_id
                for message_id in processed_message_ids
                if current_edited_at.get(message_id)
                == observed_edited_at.get(message_id)
            ]
        else:
            fenced = list(processed_message_ids)
        marked = await self._messages.mark_guard_processed(
            fenced, processed_at=analyzed_at
        )
        if marked != len(processed_message_ids):
            self._messages._guard_processed = markers_before
            raise GuardProcessingIntegrityError(
                f"expected to mark {len(processed_message_ids)} messages for "
                f"{child_user_id}/{chat_id} but marked {marked}"
            )
        remaining = await self._messages.count_pending_for_guard(
            user_id=child_user_id, chat_id=chat_id
        )
        if remaining > 0:
            deferred = await self._state.defer_analysis(
                child_user_id,
                chat_id,
                state.activity_version,
                retry_at=analyzed_at,
                reason="bounded_batch_backlog",
                analyzed_at=analyzed_at,
            )
            if not deferred:
                return "missing", remaining
            return "scheduled", remaining
        committed = await self._state.mark_processed(
            child_user_id,
            chat_id,
            state.activity_version,
            decision=GuardDecision.NONE,
            analyzed_at=analyzed_at,
            parent_should_know=parent_should_know,
        )
        if not committed:
            return "missing", 0
        return "drained", 0

    async def drain_if_no_pending(
        self,
        child_user_id: str,
        chat_id: str,
        *,
        analyzed_at: datetime,
    ) -> bool:
        if self._messages is not None:
            remaining = await self._messages.count_pending_for_guard(
                user_id=child_user_id, chat_id=chat_id
            )
            if remaining > 0:
                return False
        state: GuardChatState | None = await self._state.get(child_user_id, chat_id)
        if state is None:
            return False
        return await self._state.mark_processed(
            child_user_id,
            chat_id,
            state.activity_version,
            decision=GuardDecision.NONE,
            analyzed_at=analyzed_at,
        )


def _matches_chat_name(chat_value: str | None, chat_name: str | None) -> bool:
    return (
        not chat_name or chat_name.strip().casefold() in (chat_value or "").casefold()
    )


def _matches_decision(assessment: SafetyAssessment, decision: str | None) -> bool:
    if decision is None:
        return True
    return {
        "yes": assessment.parent_should_know is True,
        "no": assessment.parent_should_know is False,
        "unknown": assessment.parent_should_know is None,
        "uncertain": assessment.parent_should_know is None,
    }.get(decision, False)


__all__ = [
    "BatchCommitOutcome",
    "GuardJudgeJobEnqueuer",
    "GuardProcessingIntegrityError",
    "GuardSimpleAssessmentCommitRepository",
    "GuardSimpleAssessmentRepository",
    "InMemoryGuardSimpleAssessmentCommitRepository",
    "InMemoryGuardSimpleAssessmentRepository",
    "NewsletterCommitOutcome",
    "NewsletterV2CommitOutcome",
]
