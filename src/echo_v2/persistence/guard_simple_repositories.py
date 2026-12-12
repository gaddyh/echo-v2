"""Persistence contracts for isolated Baseline B assessment history."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
from typing import Protocol, runtime_checkable

from echo_v2.domain.guard import GuardChatState
from echo_v2.domain.guard_judge_evaluation import GuardJudgeJobPayload
from echo_v2.domain.guard_simple import SafetyAssessment
from echo_v2.persistence.chat_repositories import InMemoryMessageRepository
from echo_v2.persistence.guard_repositories import GuardChatStateRepository
from echo_v2.persistence.parent_attention_delivery import (
    ParentAttentionDeliveryOutcomeRepository,
)
from echo_v2.services.guard_taxonomy import GuardDecision


class GuardProcessingIntegrityError(RuntimeError):
    """Fewer messages were marked processed than were selected for the batch."""


@runtime_checkable
class GuardSimpleAssessmentCommitRepository(Protocol):
    async def commit_if_current(
        self,
        *,
        child_user_id: str,
        chat_id: str,
        target_version: int,
        assessment: SafetyAssessment,
        judge_job: GuardJudgeJobPayload | None = None,
    ) -> tuple[str, str | None]:
        """Durably persist the assessment (no message marking, no schedule drain)."""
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
    ) -> None:
        self._state = state_repo
        self._assessments = assessment_repo
        self._outcomes = outcome_repo
        self._judge_evaluations = judge_evaluations
        self._messages = messages

    async def commit_if_current(
        self,
        *,
        child_user_id: str,
        chat_id: str,
        target_version: int,
        assessment: SafetyAssessment,
        judge_job: GuardJudgeJobPayload | None = None,
    ) -> tuple[str, str | None]:
        state: GuardChatState | None = await self._state.get(child_user_id, chat_id)
        if state is None:
            return "missing", None
        assessment_id = await self._assessments.save(assessment)
        analyzed_at = datetime.now(timezone.utc)
        retry_at_value = assessment.diagnostics.get("next_media_retry_at")
        retry_at = retry_at_value if isinstance(retry_at_value, datetime) else None
        retryable = (
            assessment.diagnostics.get("retryable_media_evidence") is True
            and retry_at is not None
        )
        if retryable:
            assert retry_at is not None
            deferred = await self._state.defer_analysis(
                child_user_id,
                chat_id,
                state.activity_version,
                retry_at=retry_at,
                reason="incomplete_media_evidence",
                analyzed_at=analyzed_at,
            )
            return ("deferred", assessment_id) if deferred else ("stale", None)
        if judge_job is not None and self._judge_evaluations is not None:
            await self._judge_evaluations.enqueue(
                child_user_id=child_user_id,
                assessment_id=assessment_id,
                payload=judge_job,
            )
        return "committed", assessment_id

    async def advance_processing_checkpoint(
        self,
        *,
        child_user_id: str,
        chat_id: str,
        processed_message_ids: list[str],
        analyzed_at: datetime,
        parent_should_know: bool | None = None,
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
        marked = await self._messages.mark_guard_processed(
            list(processed_message_ids), processed_at=analyzed_at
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
    "GuardJudgeJobEnqueuer",
    "GuardProcessingIntegrityError",
    "GuardSimpleAssessmentCommitRepository",
    "GuardSimpleAssessmentRepository",
    "InMemoryGuardSimpleAssessmentCommitRepository",
    "InMemoryGuardSimpleAssessmentRepository",
]
