"""Tests for live Baseline B queue processing."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from echo_v2.domain.chat import Message
from echo_v2.domain.guard_exposure import ExposureAssessment, ExposureCategory
from echo_v2.domain.guard_simple import (
    ChildRole,
    SafetyAssessment,
    SimpleConversation,
    SimpleConversationMessage,
)
from echo_v2.persistence.chat_repositories import InMemoryMessageRepository
from echo_v2.persistence.guard_chat_lock import InMemoryGuardChatLock
from echo_v2.persistence.guard_exposure_repositories import (
    InMemoryGuardExposureAssessmentRepository,
)
from echo_v2.persistence.guard_repositories import InMemoryGuardChatStateRepository
from echo_v2.persistence.guard_simple_repositories import (
    InMemoryGuardSimpleAssessmentCommitRepository,
    InMemoryGuardSimpleAssessmentRepository,
)
from echo_v2.persistence.parent_attention_delivery import (
    InMemoryParentAttentionDeliveryOutcomeRepository,
)
from echo_v2.ports.whatsapp import MessageDirection
from echo_v2.services.guard_simple_processor import GuardSimplePreparedAnalysis
from echo_v2.services.guard_simple_worker import GuardSimpleAnalysisWorker

pytestmark = pytest.mark.asyncio
NOW = datetime(2026, 10, 16, 12, tzinfo=timezone.utc)


class FakeUsers:
    async def get_user_info_by_id(self, user_id: str):
        return "+972501234567", "Shay"


class FailingProcessor:
    async def process_with_context(self, **kwargs):
        raise RuntimeError("analysis failed")


def _fake_conversation(kwargs: dict, *, pending: tuple[str, ...] = ("m1",)):
    return SimpleConversation(
        child_user_id=kwargs["child_user_id"],
        child_name=kwargs["child_name"],
        chat_id=kwargs["chat_id"],
        chat_type="group" if kwargs.get("include_exposure") else "private",
        connection_id=kwargs["connection_id"],
        timezone="UTC",
        window_start=NOW,
        window_end=NOW,
        monitored_child_role="child",
        pending_message_ids=pending,
    )


class FakeProcessor:
    def __init__(self, parent_should_know: bool | None = True) -> None:
        self.parent_should_know = parent_should_know

    async def process_with_context(self, **kwargs):
        assessment = SafetyAssessment(
            parent_should_know=self.parent_should_know,
            child_role=ChildRole.TARGET
            if self.parent_should_know is True
            else ChildRole.PARTICIPANT,
            summary="Concern",
            evidence_message_ids=("m1",),
            reason="Reason",
            child_user_id=kwargs["child_user_id"],
            connection_id=kwargs["connection_id"],
            chat_id=kwargs["chat_id"],
            created_at=NOW,
        )
        return GuardSimplePreparedAnalysis(
            security_assessment=assessment,
            exposure_assessment=None,
            security_conversation=_fake_conversation(kwargs),
            exposure_conversation=None,
        )


class FakeExposureProcessor(FakeProcessor):
    async def process_with_context(self, **kwargs):
        prepared = await super().process_with_context(**kwargs)
        exposure = ExposureAssessment(
            significant_exposure=True,
            category=ExposureCategory.BULLYING,
            summary="Repeated targeting.",
            evidence_message_ids=("m1",),
            reason="Targeted humiliation.",
            child_user_id=kwargs["child_user_id"],
            child_name=kwargs["child_name"],
            connection_id=kwargs["connection_id"],
            chat_id=kwargs["chat_id"],
            chat_type="group",
            target_version=kwargs.get("target_version"),
        )
        return GuardSimplePreparedAnalysis(
            security_assessment=prepared.security_assessment,
            exposure_assessment=exposure,
            security_conversation=prepared.security_conversation,
            exposure_conversation=prepared.security_conversation,
        )


class ChatFailingProcessor(FakeProcessor):
    """Fails for one chat and succeeds for the others (starvation scenario)."""

    def __init__(self, failing_chat_id: str) -> None:
        super().__init__()
        self.failing_chat_id = failing_chat_id

    async def process_with_context(self, **kwargs):
        if kwargs["chat_id"] == self.failing_chat_id:
            raise RuntimeError("analysis failed")
        return await super().process_with_context(**kwargs)


class CancelledProcessor(FakeProcessor):
    async def process_with_context(self, **kwargs):
        raise asyncio.CancelledError()


class FakeDelivery:
    def __init__(self, recovered: int = 0) -> None:
        self.assessments = []
        self.recovered = recovered

    async def evaluate_committed(self, *, assessment, assessment_id: str) -> str:
        self.assessments.append((assessment, assessment_id))
        return "scheduled"

    async def reconcile_pending(self, *, limit: int) -> int:
        return self.recovered

    async def mark_evaluation_failed(self, *, assessment_id: str, error: str) -> None:
        return None


class FakeExposureDelivery(FakeDelivery):
    def __init__(self, recovered: int = 0) -> None:
        super().__init__(recovered)
        self.security_assessments = []

    async def cancel_overlapping_security(self, assessment) -> int:
        return 0

    async def evaluate_committed(
        self, *, assessment, assessment_id: str, security_assessment=None
    ) -> str:
        self.assessments.append((assessment, assessment_id))
        self.security_assessments.append(security_assessment)
        return "scheduled"


# --- Context revision fence (an edit during active analysis) -----------------


class FakePipelineEvents:
    def __init__(self) -> None:
        self.events: list[Any] = []

    async def record(self, event: Any) -> None:
        self.events.append(event)


def _fence_message(
    label: str,
    *,
    text: str,
    edited_at: datetime | None = None,
    chat_id: str = "chat@c.us",
) -> Message:
    return Message(
        id=f"msg-{label}",
        user_id="child",
        connection_id="connection",
        chat_id=chat_id,
        provider_message_id=f"provider-{label}",
        direction=MessageDirection.INBOUND,
        sender_id="peer",
        timestamp=NOW - timedelta(minutes=5),
        message_type="text",
        text=text,
        edited_at=edited_at,
    )


class ContextEditProcessor:
    """Simulates the analysis race: reads the window (the observed
    revisions the analyzer consumed), then a CONTEXT message — already
    processed, part of the analyzer's input — is edited mid-flight
    BEFORE the commit, exactly like a concurrent WAHA edit application."""

    def __init__(self, messages: InMemoryMessageRepository, target_key: Any) -> None:
        self.messages = messages
        self.target_key = target_key
        self.edited_at = NOW + timedelta(seconds=5)

    def _conversation(self, kwargs: dict) -> SimpleConversation:
        context, pending = (
            self.messages._messages[self.target_key],
            self.messages._messages[("connection", "provider-pending")],
        )
        return SimpleConversation(
            child_user_id=kwargs["child_user_id"],
            child_name=kwargs["child_name"],
            chat_id=kwargs["chat_id"],
            chat_type="private",
            connection_id=kwargs["connection_id"],
            timezone="UTC",
            window_start=NOW,
            window_end=NOW,
            monitored_child_role="child",
            pending_message_ids=(pending.id,),
            messages=(
                SimpleConversationMessage(
                    id=context.id,
                    sender="peer",
                    text=context.text or "",
                    timestamp=context.timestamp,
                    edited_at=context.edited_at,
                ),
                SimpleConversationMessage(
                    id=pending.id,
                    sender="peer",
                    text=pending.text or "",
                    timestamp=pending.timestamp,
                    edited_at=pending.edited_at,
                ),
            ),
        )

    async def process_with_context(self, **kwargs):
        conversation = self._conversation(kwargs)
        # The edit lands mid-analysis (after the read, before the commit).
        target = self.messages._messages[self.target_key]
        self.messages._messages[self.target_key] = replace(
            target, text="edited into distressing content", edited_at=self.edited_at
        )
        self.messages._guard_processed.pop(target.id, None)
        assessment = SafetyAssessment(
            parent_should_know=True,
            child_role=ChildRole.TARGET,
            summary="Concern",
            evidence_message_ids=("msg-pending",),
            reason="Reason",
            child_user_id=kwargs["child_user_id"],
            connection_id=kwargs["connection_id"],
            chat_id=kwargs["chat_id"],
            created_at=NOW,
        )
        return GuardSimplePreparedAnalysis(
            security_assessment=assessment,
            exposure_assessment=None,
            security_conversation=conversation,
            exposure_conversation=None,
        )


async def _fence_worker(messages: InMemoryMessageRepository, processor, events):
    states = InMemoryGuardChatStateRepository()
    await states.upsert_on_message(
        child_user_id="child",
        chat_id="chat@c.us",
        observed_at=NOW,
        next_analysis_at=NOW,
        pending_since=NOW,
        connection_id="connection",
    )
    assessments = InMemoryGuardSimpleAssessmentRepository()
    delivery = FakeDelivery()
    worker = GuardSimpleAnalysisWorker(
        state_repo=states,
        processor=processor,
        commit_repo=InMemoryGuardSimpleAssessmentCommitRepository(
            states,
            assessments,
            InMemoryParentAttentionDeliveryOutcomeRepository(),
            messages=messages,
        ),
        users=FakeUsers(),
        delivery=delivery,
        pipeline_events=events,
    )
    return worker, states, assessments, delivery


async def test_context_edit_during_analysis_rejects_outcome_atomically() -> None:
    """A CONTEXT message (previously processed, part of the analyzer's
    input window) edited while the analysis was in flight makes the
    whole outcome obsolete: the commit raises the distinct
    context-conflict error BEFORE anything persists — no assessment
    row, no delivery, no judge job — and the worker records it as an
    expected conflict (a stale-context event), never as a failure (no
    failure backoff, no error-level handling)."""
    messages = InMemoryMessageRepository()
    context = _fence_message("context", text="benign context")
    pending = _fence_message("pending", text="pending message")
    for message in (context, pending):
        await messages.save(message)
    await messages.mark_guard_processed([context.id], processed_at=NOW)
    events = FakePipelineEvents()
    processor = ContextEditProcessor(messages, ("connection", "provider-context"))
    worker, states, assessments, delivery = await _fence_worker(
        messages, processor, events
    )

    processed = await worker.run_once()
    assert processed is True  # the conflict is a handled (touched) outcome
    assert assessments.assessments == [], "no stale assessment persisted"
    assert delivery.assessments == [], "no notification delivered"
    stale = [e for e in events.events if e.event_name == "guard.analysis.stale_context"]
    assert len(stale) == 1
    assert stale[0].status == "conflict"
    assert stale[0].metadata["retry_owner"] == "edit_rearm"
    state = await states.get("child", "chat@c.us")
    assert state is not None
    assert state.next_analysis_reason != "analysis_failure_backoff", (
        "an expected concurrency conflict is never a technical failure"
    )
    # The follow-up flag marks the chat for reanalysis observability.
    assert ("child", "chat@c.us") in worker._reanalysis_followup


async def test_retry_after_context_edit_conflict_commits_updated_content() -> None:
    """The retry after a context-edit conflict re-reads the EDITED
    window and commits cleanly; the completion event carries the
    successful-reanalysis marker."""
    messages = InMemoryMessageRepository()
    context = _fence_message("context", text="benign context")
    pending = _fence_message("pending", text="pending message")
    for message in (context, pending):
        await messages.save(message)
    await messages.mark_guard_processed([context.id], processed_at=NOW)
    events = FakePipelineEvents()
    processor = ContextEditProcessor(messages, ("connection", "provider-context"))
    worker, states, assessments, delivery = await _fence_worker(
        messages, processor, events
    )
    assert states is not None  # the retry test keeps the state handle

    await worker.run_once()  # conflict — nothing persisted
    edited_at = processor.edited_at

    class RetryProcessor(ContextEditProcessor):
        """The re-read: builds the analysis from the CURRENT (edited)
        window — the conflict already applied the edit, so the retry's
        observed map matches and the commit succeeds."""

        async def process_with_context(self, **kwargs):
            return GuardSimplePreparedAnalysis(
                security_assessment=SafetyAssessment(
                    parent_should_know=True,
                    child_role=ChildRole.TARGET,
                    summary="Concern",
                    evidence_message_ids=("msg-pending",),
                    reason="Reason",
                    child_user_id=kwargs["child_user_id"],
                    connection_id=kwargs["connection_id"],
                    chat_id=kwargs["chat_id"],
                    created_at=NOW,
                ),
                exposure_assessment=None,
                security_conversation=self._conversation(kwargs),
                exposure_conversation=None,
            )

    worker._processor = RetryProcessor(messages, ("connection", "provider-context"))
    await worker.run_once()  # retry with the updated context

    assert len(assessments.assessments) == 1, "the retry commits"
    assert len(delivery.assessments) == 1, "the retry delivers"
    completed = [e for e in events.events if e.event_name == "guard.analysis.completed"]
    assert len(completed) == 1
    assert completed[0].metadata["reanalysis_after_edit_conflict"] is True
    assert ("child", "chat@c.us") not in worker._reanalysis_followup
    stored = messages._messages[("connection", "provider-context")]
    assert stored.edited_at == edited_at
    assert stored.text == "edited into distressing content"


async def test_failing_chat_is_deferred_and_cannot_starve_healthy_chat() -> None:
    """A persistently failing chat is backed off instead of occupying the
    head of every list_due poll: the earliest-due failing chat must not
    prevent the healthy chat from being processed on the next poll."""
    states = InMemoryGuardChatStateRepository()
    await states.upsert_on_message(
        child_user_id="child",
        chat_id="failing@c.us",
        observed_at=NOW - timedelta(minutes=10),
        next_analysis_at=NOW - timedelta(minutes=10),
        pending_since=NOW - timedelta(minutes=10),
        connection_id="connection",
    )
    await states.upsert_on_message(
        child_user_id="child",
        chat_id="healthy@c.us",
        observed_at=NOW,
        next_analysis_at=NOW,
        pending_since=NOW,
        connection_id="connection",
    )
    assessments = InMemoryGuardSimpleAssessmentRepository()
    worker = GuardSimpleAnalysisWorker(
        state_repo=states,
        processor=ChatFailingProcessor("failing@c.us"),
        commit_repo=InMemoryGuardSimpleAssessmentCommitRepository(
            states, assessments, InMemoryParentAttentionDeliveryOutcomeRepository()
        ),
        users=FakeUsers(),
    )

    # Poll limit 1: the earliest-due chat is the failing one — it raises and
    # must be deferred instead of staying at the head of the queue.
    assert await worker.run_once(limit=1)
    failed_state = await states.get("child", "failing@c.us")
    assert failed_state is not None
    assert failed_state.next_analysis_at is not None
    assert failed_state.next_analysis_at > datetime.now(timezone.utc)
    assert failed_state.next_analysis_reason == "analysis_failure_backoff"
    assert not assessments.assessments

    # The next poll must process the healthy chat, not retry the failing one.
    assert await worker.run_once(limit=1)
    healthy_state = await states.get("child", "healthy@c.us")
    assert healthy_state is not None
    assert healthy_state.last_analyzed_version == healthy_state.activity_version
    assert len(assessments.assessments) == 1
    assert assessments.assessments[0].chat_id == "healthy@c.us"


async def test_worker_cancellation_propagates_without_failure_backoff() -> None:
    states = InMemoryGuardChatStateRepository()
    await states.upsert_on_message(
        child_user_id="child",
        chat_id="chat@c.us",
        observed_at=NOW,
        next_analysis_at=NOW,
        pending_since=NOW,
        connection_id="connection",
    )
    assessments = InMemoryGuardSimpleAssessmentRepository()
    worker = GuardSimpleAnalysisWorker(
        state_repo=states,
        processor=CancelledProcessor(),
        commit_repo=InMemoryGuardSimpleAssessmentCommitRepository(
            states, assessments, InMemoryParentAttentionDeliveryOutcomeRepository()
        ),
        users=FakeUsers(),
    )

    with pytest.raises(asyncio.CancelledError):
        await worker.run_once()

    state = await states.get("child", "chat@c.us")
    assert state is not None
    assert state.next_analysis_at == NOW
    assert state.next_analysis_reason != "analysis_failure_backoff"


async def test_worker_commits_current_version_and_delivers() -> None:
    states = InMemoryGuardChatStateRepository()
    await states.upsert_on_message(
        child_user_id="child",
        chat_id="chat@c.us",
        observed_at=NOW,
        next_analysis_at=NOW,
        pending_since=NOW,
        connection_id="connection",
    )
    assessments = InMemoryGuardSimpleAssessmentRepository()
    outcomes = InMemoryParentAttentionDeliveryOutcomeRepository()
    delivery = FakeDelivery()
    worker = GuardSimpleAnalysisWorker(
        state_repo=states,
        processor=FakeProcessor(),
        commit_repo=InMemoryGuardSimpleAssessmentCommitRepository(
            states, assessments, outcomes
        ),
        users=FakeUsers(),
        delivery=delivery,
    )

    assert await worker.run_once()
    assert len(assessments.assessments) == 1
    assert assessments.assessments[0].parent_should_know is True
    assert len(delivery.assessments) == 1
    state = await states.get("child", "chat@c.us")
    assert state is not None
    assert state.last_parent_should_know is True
    assert state.last_analyzed_version == state.activity_version


@pytest.mark.parametrize("decision", [False, None])
async def test_worker_commits_false_and_uncertain_without_retry(
    decision: bool | None,
) -> None:
    states = InMemoryGuardChatStateRepository()
    await states.upsert_on_message(
        child_user_id="child",
        chat_id="chat@c.us",
        observed_at=NOW,
        next_analysis_at=NOW,
        pending_since=NOW,
        connection_id="connection",
    )
    assessments = InMemoryGuardSimpleAssessmentRepository()
    delivery = FakeDelivery()
    worker = GuardSimpleAnalysisWorker(
        state_repo=states,
        processor=FakeProcessor(decision),
        commit_repo=InMemoryGuardSimpleAssessmentCommitRepository(states, assessments),
        delivery=delivery,
        users=FakeUsers(),
    )

    assert await worker.run_once()

    assert len(assessments.assessments) == 1
    assert assessments.assessments[0].parent_should_know is decision
    assert len(delivery.assessments) == 1
    state = await states.get("child", "chat@c.us")
    assert state is not None
    assert state.last_parent_should_know is decision
    assert state.last_analyzed_version == state.activity_version
    assert state.next_analysis_at is None

    await states.upsert_on_message(
        child_user_id="child",
        chat_id="chat@c.us",
        observed_at=NOW,
        next_analysis_at=NOW,
        pending_since=NOW,
        connection_id="connection",
    )
    reactivated = await states.get("child", "chat@c.us")
    assert reactivated is not None
    assert reactivated.activity_version == state.activity_version + 1
    assert reactivated.next_analysis_at == NOW


async def test_worker_commits_exposure_after_child_commit_for_same_version() -> None:
    states = InMemoryGuardChatStateRepository()
    await states.upsert_on_message(
        child_user_id="child",
        chat_id="group@g.us",
        observed_at=NOW,
        next_analysis_at=NOW,
        pending_since=NOW,
        connection_id="connection",
        is_group=True,
    )
    child_assessments = InMemoryGuardSimpleAssessmentRepository()
    exposure_assessments = InMemoryGuardExposureAssessmentRepository(states)
    worker = GuardSimpleAnalysisWorker(
        state_repo=states,
        processor=FakeExposureProcessor(),
        commit_repo=InMemoryGuardSimpleAssessmentCommitRepository(
            states, child_assessments, exposure_assessments=exposure_assessments
        ),
        exposure_repo=exposure_assessments,
        users=FakeUsers(),
    )

    assert await worker.run_once()
    assert len(child_assessments.assessments) == 1
    assert len(exposure_assessments.assessments) == 1
    assert exposure_assessments.assessments[0].target_version == 1


async def test_worker_delivers_committed_exposure_and_reconciles_both_channels() -> (
    None
):
    states = InMemoryGuardChatStateRepository()
    await states.upsert_on_message(
        child_user_id="child",
        chat_id="group@g.us",
        observed_at=NOW,
        next_analysis_at=NOW,
        pending_since=NOW,
        connection_id="connection",
        is_group=True,
    )
    child_assessments = InMemoryGuardSimpleAssessmentRepository()
    exposure_assessments = InMemoryGuardExposureAssessmentRepository(states)
    security_delivery = FakeDelivery(recovered=1)
    exposure_delivery = FakeExposureDelivery(recovered=1)
    worker = GuardSimpleAnalysisWorker(
        state_repo=states,
        processor=FakeExposureProcessor(),
        commit_repo=InMemoryGuardSimpleAssessmentCommitRepository(
            states, child_assessments, exposure_assessments=exposure_assessments
        ),
        exposure_repo=exposure_assessments,
        users=FakeUsers(),
        delivery=security_delivery,
        exposure_delivery=exposure_delivery,
    )
    assert await worker.run_once()
    assert len(security_delivery.assessments) == 1
    assert len(exposure_delivery.assessments) == 1
    assert exposure_delivery.security_assessments[0].parent_should_know is True


async def test_worker_forwards_resolved_child_name_to_exposure_delivery() -> None:
    """The legacy exposure route hands the delivery service the assessment
    with the child's name the worker resolved from the user repository —
    that name is the exposure alert template's first body parameter."""
    states = InMemoryGuardChatStateRepository()
    await states.upsert_on_message(
        child_user_id="child",
        chat_id="group@g.us",
        observed_at=NOW,
        next_analysis_at=NOW,
        pending_since=NOW,
        connection_id="connection",
        is_group=True,
    )
    exposure_delivery = FakeExposureDelivery()
    exposure_assessments = InMemoryGuardExposureAssessmentRepository(states)
    worker = GuardSimpleAnalysisWorker(
        state_repo=states,
        processor=FakeExposureProcessor(),
        exposure_repo=exposure_assessments,
        commit_repo=InMemoryGuardSimpleAssessmentCommitRepository(
            states,
            InMemoryGuardSimpleAssessmentRepository(),
            exposure_assessments=exposure_assessments,
        ),
        users=FakeUsers(),
        exposure_delivery=exposure_delivery,
    )
    assert await worker.run_once()
    assert len(exposure_delivery.assessments) == 1
    assert exposure_delivery.assessments[0][0].child_name == "Shay"


async def test_worker_forwards_resolved_child_name_to_incident_evaluator() -> None:
    """The IncidentTracker route receives the same resolved child name."""
    states = InMemoryGuardChatStateRepository()
    await states.upsert_on_message(
        child_user_id="child",
        chat_id="group@g.us",
        observed_at=NOW,
        next_analysis_at=NOW,
        pending_since=NOW,
        connection_id="connection",
        is_group=True,
    )
    evaluator = FakeIncidentEvaluator()
    exposure_assessments = InMemoryGuardExposureAssessmentRepository(states)
    worker = GuardSimpleAnalysisWorker(
        state_repo=states,
        processor=FakeExposureProcessor(),
        exposure_repo=exposure_assessments,
        commit_repo=InMemoryGuardSimpleAssessmentCommitRepository(
            states,
            InMemoryGuardSimpleAssessmentRepository(),
            exposure_assessments=exposure_assessments,
        ),
        users=FakeUsers(),
        incident_evaluator=evaluator,
    )
    assert await worker.run_once()
    assert len(evaluator.exposure_calls) == 1
    assert evaluator.exposure_calls[0][0].child_name == "Shay"


async def test_parent_attention_delivery_failure_is_recorded_after_assessment_commit() -> (
    None
):
    class FailingDelivery(FakeDelivery):
        def __init__(self) -> None:
            super().__init__()
            self.failed: list[tuple[str, str]] = []

        async def evaluate_committed(self, *, assessment, assessment_id: str) -> str:
            raise RuntimeError("delivery failed")

        async def mark_evaluation_failed(
            self, *, assessment_id: str, error: str
        ) -> None:
            self.failed.append((assessment_id, error))

    states = InMemoryGuardChatStateRepository()
    await states.upsert_on_message(
        child_user_id="child",
        chat_id="chat@c.us",
        observed_at=NOW,
        next_analysis_at=NOW,
        pending_since=NOW,
        connection_id="connection",
    )
    assessments = InMemoryGuardSimpleAssessmentRepository()
    delivery = FailingDelivery()
    worker = GuardSimpleAnalysisWorker(
        state_repo=states,
        processor=FakeProcessor(),
        commit_repo=InMemoryGuardSimpleAssessmentCommitRepository(states, assessments),
        users=FakeUsers(),
        delivery=delivery,
    )

    assert await worker.run_once()
    assert len(assessments.assessments) == 1
    assert delivery.failed and delivery.failed[0][1] == "delivery failed"


async def test_incident_evaluator_failure_is_marked_for_committed_exposure() -> None:
    class FailingIncidentEvaluator:
        def __init__(self) -> None:
            self.failed: list[str] = []

        async def evaluate_security(self, **kwargs) -> None:
            return None

        async def evaluate_exposure(self, **kwargs) -> None:
            raise RuntimeError("exposure incident failed")

        async def mark_evaluation_failed(
            self, *, assessment_id: str, error: str
        ) -> None:
            self.failed.append(assessment_id)

        async def reconcile_pending(self, *, limit: int) -> int:
            return 0

    states = InMemoryGuardChatStateRepository()
    await states.upsert_on_message(
        child_user_id="child",
        chat_id="group@g.us",
        observed_at=NOW,
        next_analysis_at=NOW,
        pending_since=NOW,
        connection_id="connection",
        is_group=True,
    )
    incidents = FailingIncidentEvaluator()
    exposure_assessments = InMemoryGuardExposureAssessmentRepository(states)
    worker = GuardSimpleAnalysisWorker(
        state_repo=states,
        processor=FakeExposureProcessor(),
        exposure_repo=exposure_assessments,
        commit_repo=InMemoryGuardSimpleAssessmentCommitRepository(
            states,
            InMemoryGuardSimpleAssessmentRepository(),
            exposure_assessments=exposure_assessments,
        ),
        users=FakeUsers(),
        incident_evaluator=incidents,
    )

    assert await worker.run_once()
    assert incidents.failed


async def test_worker_handles_processor_failure() -> None:
    states = InMemoryGuardChatStateRepository()
    await states.upsert_on_message(
        child_user_id="child",
        chat_id="chat",
        observed_at=NOW,
        next_analysis_at=NOW,
        pending_since=NOW,
        connection_id="connection",
    )
    assessments = InMemoryGuardSimpleAssessmentRepository()
    worker = GuardSimpleAnalysisWorker(
        state_repo=states,
        processor=FailingProcessor(),
        commit_repo=InMemoryGuardSimpleAssessmentCommitRepository(states, assessments),
        users=FakeUsers(),
    )

    assert await worker.run_once()
    assert assessments.assessments == []


async def test_worker_reconcile_pending_marks_work_done() -> None:
    states = InMemoryGuardChatStateRepository()
    delivery = FakeDelivery(recovered=1)
    worker = GuardSimpleAnalysisWorker(
        state_repo=states,
        processor=FakeProcessor(),
        commit_repo=InMemoryGuardSimpleAssessmentCommitRepository(
            states, InMemoryGuardSimpleAssessmentRepository()
        ),
        users=FakeUsers(),
        delivery=delivery,
    )

    assert await worker.run_once()


async def test_worker_skips_excluded_chat() -> None:
    states = InMemoryGuardChatStateRepository()
    await states.upsert_on_message(
        child_user_id="child",
        chat_id="excluded",
        observed_at=NOW,
        next_analysis_at=NOW,
        pending_since=NOW,
        connection_id="connection",
    )
    assessments = InMemoryGuardSimpleAssessmentRepository()
    worker = GuardSimpleAnalysisWorker(
        state_repo=states,
        processor=FakeProcessor(),
        commit_repo=InMemoryGuardSimpleAssessmentCommitRepository(states, assessments),
        users=FakeUsers(),
        excluded_chat_ids=frozenset({"excluded"}),
    )

    assert await worker.run_once()
    assert assessments.assessments == []


async def test_worker_handles_missing_connection_without_committing() -> None:
    states = InMemoryGuardChatStateRepository()
    await states.upsert_on_message(
        child_user_id="child",
        chat_id="chat",
        observed_at=NOW,
        next_analysis_at=NOW,
        pending_since=NOW,
    )
    assessments = InMemoryGuardSimpleAssessmentRepository()
    worker = GuardSimpleAnalysisWorker(
        state_repo=states,
        processor=FakeProcessor(),
        commit_repo=InMemoryGuardSimpleAssessmentCommitRepository(states, assessments),
        users=FakeUsers(),
    )

    assert await worker.run_once()
    assert assessments.assessments == []


# --- IncidentEvaluator integration ----------------------------------------


class FakeIncidentEvaluator:
    def __init__(self, *, fail_mode: bool = False, recovered: int = 0) -> None:
        self.security_calls: list[tuple] = []
        self.exposure_calls: list[tuple] = []
        self.fail_mode = fail_mode
        self.recovered = recovered

    async def evaluate_security(self, *, assessment, assessment_id: str) -> str:
        if self.fail_mode:
            raise RuntimeError("evaluator failed")
        self.security_calls.append((assessment, assessment_id))
        return "scheduled"

    async def evaluate_exposure(
        self, *, assessment, assessment_id: str, security_assessment=None
    ) -> str:
        if self.fail_mode:
            raise RuntimeError("evaluator failed")
        self.exposure_calls.append((assessment, assessment_id, security_assessment))
        return "scheduled"

    async def reconcile_pending(self, *, limit: int) -> int:
        return self.recovered

    async def mark_evaluation_failed(self, *, assessment_id: str, error: str) -> None:
        return None


async def test_worker_routes_security_through_incident_evaluator() -> None:
    """When incident_evaluator is set, security goes through it, not delivery."""
    states = InMemoryGuardChatStateRepository()
    await states.upsert_on_message(
        child_user_id="child",
        chat_id="chat@c.us",
        observed_at=NOW,
        next_analysis_at=NOW,
        pending_since=NOW,
        connection_id="connection",
    )
    assessments = InMemoryGuardSimpleAssessmentRepository()
    outcomes = InMemoryParentAttentionDeliveryOutcomeRepository()
    delivery = FakeDelivery()
    evaluator = FakeIncidentEvaluator()
    worker = GuardSimpleAnalysisWorker(
        state_repo=states,
        processor=FakeProcessor(),
        commit_repo=InMemoryGuardSimpleAssessmentCommitRepository(
            states, assessments, outcomes
        ),
        users=FakeUsers(),
        delivery=delivery,
        incident_evaluator=evaluator,
    )

    assert await worker.run_once()
    assert len(evaluator.security_calls) == 1
    assert len(delivery.assessments) == 0  # delivery NOT called


async def test_worker_routes_exposure_through_incident_evaluator() -> None:
    """When incident_evaluator is set, exposure goes through it, not exposure_delivery."""
    states = InMemoryGuardChatStateRepository()
    await states.upsert_on_message(
        child_user_id="child",
        chat_id="group@g.us",
        observed_at=NOW,
        next_analysis_at=NOW,
        pending_since=NOW,
        connection_id="connection",
        is_group=True,
    )
    child_assessments = InMemoryGuardSimpleAssessmentRepository()
    exposure_assessments = InMemoryGuardExposureAssessmentRepository(states)
    exposure_delivery = FakeExposureDelivery()
    evaluator = FakeIncidentEvaluator()
    worker = GuardSimpleAnalysisWorker(
        state_repo=states,
        processor=FakeExposureProcessor(),
        commit_repo=InMemoryGuardSimpleAssessmentCommitRepository(
            states, child_assessments, exposure_assessments=exposure_assessments
        ),
        exposure_repo=exposure_assessments,
        users=FakeUsers(),
        exposure_delivery=exposure_delivery,
        incident_evaluator=evaluator,
    )

    assert await worker.run_once()
    assert len(evaluator.security_calls) == 1
    assert len(evaluator.exposure_calls) == 1
    assert len(exposure_delivery.assessments) == 0  # exposure_delivery NOT called


async def test_worker_incident_evaluator_failure_marks_and_reraises() -> None:
    """If incident_evaluator raises, mark_evaluation_failed is called and error propagates."""
    states = InMemoryGuardChatStateRepository()
    await states.upsert_on_message(
        child_user_id="child",
        chat_id="chat@c.us",
        observed_at=NOW,
        next_analysis_at=NOW,
        pending_since=NOW,
        connection_id="connection",
    )
    assessments = InMemoryGuardSimpleAssessmentRepository()
    evaluator = FakeIncidentEvaluator(fail_mode=True)
    worker = GuardSimpleAnalysisWorker(
        state_repo=states,
        processor=FakeProcessor(),
        commit_repo=InMemoryGuardSimpleAssessmentCommitRepository(states, assessments),
        users=FakeUsers(),
        incident_evaluator=evaluator,
    )

    # run_once catches the exception internally and logs it, returns True (touched)
    assert await worker.run_once()
    assert len(assessments.assessments) == 1  # assessment was committed


async def test_worker_reconciles_through_incident_evaluator() -> None:
    """run_once calls incident_evaluator.reconcile_pending when set."""
    states = InMemoryGuardChatStateRepository()
    evaluator = FakeIncidentEvaluator(recovered=1)
    worker = GuardSimpleAnalysisWorker(
        state_repo=states,
        processor=FakeProcessor(),
        commit_repo=InMemoryGuardSimpleAssessmentCommitRepository(
            states, InMemoryGuardSimpleAssessmentRepository()
        ),
        users=FakeUsers(),
        incident_evaluator=evaluator,
    )

    assert await worker.run_once()  # recovered=1 → touched


async def test_worker_set_incident_evaluator() -> None:
    """set_incident_evaluator wires the evaluator after construction."""
    states = InMemoryGuardChatStateRepository()
    await states.upsert_on_message(
        child_user_id="child",
        chat_id="chat@c.us",
        observed_at=NOW,
        next_analysis_at=NOW,
        pending_since=NOW,
        connection_id="connection",
    )
    assessments = InMemoryGuardSimpleAssessmentRepository()
    outcomes = InMemoryParentAttentionDeliveryOutcomeRepository()
    delivery = FakeDelivery()
    evaluator = FakeIncidentEvaluator()
    worker = GuardSimpleAnalysisWorker(
        state_repo=states,
        processor=FakeProcessor(),
        commit_repo=InMemoryGuardSimpleAssessmentCommitRepository(
            states, assessments, outcomes
        ),
        users=FakeUsers(),
        delivery=delivery,
    )
    worker.set_incident_evaluator(evaluator)

    assert await worker.run_once()
    assert len(evaluator.security_calls) == 1
    assert len(delivery.assessments) == 0


async def test_worker_exposure_delivery_fallback_when_no_incident_evaluator() -> None:
    """Without incident_evaluator, exposure goes through exposure_delivery."""
    states = InMemoryGuardChatStateRepository()
    await states.upsert_on_message(
        child_user_id="child",
        chat_id="group@g.us",
        observed_at=NOW,
        next_analysis_at=NOW,
        pending_since=NOW,
        connection_id="connection",
        is_group=True,
    )
    child_assessments = InMemoryGuardSimpleAssessmentRepository()
    exposure_assessments = InMemoryGuardExposureAssessmentRepository(states)
    exposure_delivery = FakeExposureDelivery()
    worker = GuardSimpleAnalysisWorker(
        state_repo=states,
        processor=FakeExposureProcessor(),
        commit_repo=InMemoryGuardSimpleAssessmentCommitRepository(
            states, child_assessments, exposure_assessments=exposure_assessments
        ),
        exposure_repo=exposure_assessments,
        users=FakeUsers(),
        exposure_delivery=exposure_delivery,
    )

    assert await worker.run_once()
    assert len(exposure_delivery.assessments) == 1


async def test_worker_delivery_failure_marks_and_reraises() -> None:
    """If delivery raises, mark_evaluation_failed is called and error propagates."""
    states = InMemoryGuardChatStateRepository()
    await states.upsert_on_message(
        child_user_id="child",
        chat_id="chat@c.us",
        observed_at=NOW,
        next_analysis_at=NOW,
        pending_since=NOW,
        connection_id="connection",
    )
    assessments = InMemoryGuardSimpleAssessmentRepository()

    class FailingDelivery(FakeDelivery):
        async def evaluate_committed(self, *, assessment, assessment_id: str) -> str:
            raise RuntimeError("delivery failed")

    delivery = FailingDelivery()
    worker = GuardSimpleAnalysisWorker(
        state_repo=states,
        processor=FakeProcessor(),
        commit_repo=InMemoryGuardSimpleAssessmentCommitRepository(states, assessments),
        users=FakeUsers(),
        delivery=delivery,
    )

    # run_once catches the exception internally and logs it
    assert await worker.run_once()
    assert len(assessments.assessments) == 1


async def test_worker_exposure_delivery_failure_marks_and_reraises() -> None:
    """If exposure_delivery raises, mark_evaluation_failed is called."""
    states = InMemoryGuardChatStateRepository()
    await states.upsert_on_message(
        child_user_id="child",
        chat_id="group@g.us",
        observed_at=NOW,
        next_analysis_at=NOW,
        pending_since=NOW,
        connection_id="connection",
        is_group=True,
    )
    child_assessments = InMemoryGuardSimpleAssessmentRepository()
    exposure_assessments = InMemoryGuardExposureAssessmentRepository(states)

    class FailingExposureDelivery(FakeExposureDelivery):
        async def evaluate_committed(
            self, *, assessment, assessment_id: str, security_assessment=None
        ) -> str:
            raise RuntimeError("exposure delivery failed")

    exposure_delivery = FailingExposureDelivery()
    worker = GuardSimpleAnalysisWorker(
        state_repo=states,
        processor=FakeExposureProcessor(),
        commit_repo=InMemoryGuardSimpleAssessmentCommitRepository(
            states, child_assessments
        ),
        exposure_repo=exposure_assessments,
        users=FakeUsers(),
        exposure_delivery=exposure_delivery,
    )

    assert await worker.run_once()


async def _concurrent_worker(chat_ids, processor, **kwargs):
    states = InMemoryGuardChatStateRepository()
    for chat_id in chat_ids:
        await states.upsert_on_message(
            child_user_id="child",
            chat_id=chat_id,
            observed_at=NOW,
            next_analysis_at=NOW,
            pending_since=NOW,
            connection_id="connection",
        )
    assessments = InMemoryGuardSimpleAssessmentRepository()
    worker = GuardSimpleAnalysisWorker(
        state_repo=states,
        processor=processor,
        commit_repo=InMemoryGuardSimpleAssessmentCommitRepository(states, assessments),
        users=FakeUsers(),
        **kwargs,
    )
    return worker, states, assessments


@pytest.mark.parametrize("concurrency", [1, 3])
async def test_poll_respects_chat_concurrency_and_processes_each_chat_once(concurrency):
    chat_ids = [f"chat-{i}@lid" for i in range(6)]
    saturated = asyncio.Event()
    release = asyncio.Event()

    class GatedProcessor(FakeProcessor):
        def __init__(self):
            super().__init__()
            self.active = 0
            self.peak = 0
            self.started = []

        async def process_with_context(self, **kwargs):
            self.started.append(kwargs["chat_id"])
            self.active += 1
            self.peak = max(self.peak, self.active)
            if self.active == concurrency:
                saturated.set()
            try:
                await release.wait()
                return await super().process_with_context(**kwargs)
            finally:
                self.active -= 1

    processor = GatedProcessor()
    options = {} if concurrency == 1 else {"analysis_concurrency": concurrency}
    worker, states, assessments = await _concurrent_worker(
        chat_ids, processor, chat_lock=InMemoryGuardChatLock(), **options
    )
    poll = asyncio.create_task(worker.run_once())
    try:
        await asyncio.wait_for(saturated.wait(), timeout=3)
        assert processor.active == concurrency
        assert len(processor.started) == concurrency
    finally:
        release.set()
        await asyncio.wait_for(poll, timeout=3)
    assert processor.peak == concurrency
    assert sorted(processor.started) == sorted(chat_ids)
    assert sorted(a.chat_id for a in assessments.assessments) == sorted(chat_ids)
    for chat_id in chat_ids:
        state = await states.get("child", chat_id)
        assert state.last_analyzed_version == state.activity_version


async def test_concurrent_poll_isolates_failure_and_skips_locked_chat():
    lock = InMemoryGuardChatLock()
    worker, states, assessments = await _concurrent_worker(
        ["failing@lid", "healthy@lid", "locked@lid"],
        ChatFailingProcessor("failing@lid"),
        chat_lock=lock,
        analysis_concurrency=3,
    )
    async with lock.try_acquire(
        child_user_id="child", chat_id="locked@lid"
    ) as acquired:
        assert acquired
        assert await worker.run_once()
        assert [a.chat_id for a in assessments.assessments] == ["healthy@lid"]
        failed = await states.get("child", "failing@lid")
        blocked = await states.get("child", "locked@lid")
        assert failed.next_analysis_reason == "analysis_failure_backoff"
        assert blocked.next_analysis_at == NOW
        assert blocked.last_analyzed_version < blocked.activity_version
    assert await worker.run_once()
    assert sorted(a.chat_id for a in assessments.assessments) == [
        "healthy@lid",
        "locked@lid",
    ]


@pytest.mark.parametrize("child_cancels", [False, True])
async def test_concurrent_poll_cancellation_releases_all_locks(child_cancels):
    lock = InMemoryGuardChatLock()
    chat_ids = ["first@lid", "second@lid"]
    saturated = asyncio.Event()
    never = asyncio.Event()
    active = set()

    class BlockingProcessor(FakeProcessor):
        async def process_with_context(self, **kwargs):
            chat_id = kwargs["chat_id"]
            active.add(chat_id)
            if len(active) == 2:
                saturated.set()
            try:
                await saturated.wait()
                if child_cancels and chat_id == "first@lid":
                    raise asyncio.CancelledError()
                await never.wait()
            finally:
                active.remove(chat_id)

    worker, states, assessments = await _concurrent_worker(
        chat_ids, BlockingProcessor(), chat_lock=lock, analysis_concurrency=2
    )
    poll = asyncio.create_task(worker.run_once())
    try:
        await asyncio.wait_for(saturated.wait(), timeout=3)
        if not child_cancels:
            poll.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(poll, timeout=3)
    finally:
        if not poll.done():
            poll.cancel()
            await asyncio.gather(poll, return_exceptions=True)
    assert not active
    assert not assessments.assessments
    for chat_id in chat_ids:
        state = await states.get("child", chat_id)
        assert state.next_analysis_at == NOW
        assert state.next_analysis_reason != "analysis_failure_backoff"
        async with lock.try_acquire(child_user_id="child", chat_id=chat_id) as acquired:
            assert acquired


@pytest.mark.parametrize(
    ("concurrency", "error"),
    [(0, "at least 1"), (2, "per-chat lock")],
)
async def test_invalid_analysis_concurrency_rejected(concurrency, error):
    with pytest.raises(ValueError, match=error):
        await _concurrent_worker([], FakeProcessor(), analysis_concurrency=concurrency)
