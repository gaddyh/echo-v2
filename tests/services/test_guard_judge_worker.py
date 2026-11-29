"""Worker integration tests for asynchronous Guard judge evaluation."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from echo_v2.domain.guard_judge_evaluation import (
    GuardJudgeEvaluation,
    GuardJudgeExpectedCorrection,
    GuardJudgeVerdict,
)
from echo_v2.domain.guard_simple import (
    ChildRole,
    SafetyAssessment,
    SimpleConversation,
    SimpleConversationMessage,
)
from echo_v2.persistence.guard_judge_evaluations import (
    InMemoryGuardJudgeEvaluationRepository,
)
from echo_v2.persistence.guard_repositories import InMemoryGuardChatStateRepository
from echo_v2.persistence.guard_simple_repositories import (
    InMemoryGuardSimpleAssessmentCommitRepository,
    InMemoryGuardSimpleAssessmentRepository,
)
from echo_v2.persistence.parent_attention_delivery import (
    InMemoryParentAttentionDeliveryOutcomeRepository,
)
from echo_v2.services.guard_simple_processor import GuardSimplePreparedAnalysis
from echo_v2.services.guard_simple_worker import GuardSimpleAnalysisWorker

NOW = datetime(2026, 11, 29, 12, tzinfo=timezone.utc)


class FakeUsers:
    async def get_user_info_by_id(self, user_id: str):
        return "+972501234567", "Shay"


class FakeProcessor:
    def __init__(self) -> None:
        self.conversation = SimpleConversation(
            child_user_id="child",
            child_name="Shay",
            chat_id="chat@c.us",
            chat_type="private",
            connection_id="connection",
            timezone="Asia/Jerusalem",
            window_start=NOW.replace(hour=0),
            window_end=NOW,
            monitored_child_role="child",
            messages=(
                SimpleConversationMessage("m1", "other", "They keep targeting Shay."),
            ),
        )
        self.assessment = SafetyAssessment(
            parent_should_know=False,
            child_role=ChildRole.PARTICIPANT,
            summary="No concern found.",
            evidence_message_ids=(),
            reason="No meaningful concern identified.",
            child_user_id="child",
            connection_id="connection",
            chat_id="chat@c.us",
            input_message_ids=("m1",),
            input_content_hash="context-hash",
            model="production-model",
            prompt_version="production-prompt-v1",
            analyzer_version="production-analyzer-v1",
            created_at=NOW,
        )

    async def process_with_context(self, **kwargs):
        return GuardSimplePreparedAnalysis(
            security_assessment=self.assessment,
            exposure_assessment=None,
            security_conversation=self.conversation,
            exposure_conversation=None,
        )


class FakeJudge:
    model = "judge-model"
    provider = "openai"
    prompt_version = "guard-security-judge-v1"
    max_retries = 0

    def estimate_max_call_cost(self, **kwargs) -> float:
        return 0.001

    def __init__(self, events: list[str], release: asyncio.Event) -> None:
        self.events = events
        self.release = release
        self.kwargs = None

    async def evaluate(self, **kwargs):
        self.kwargs = kwargs
        self.events.append("judge-started")
        await self.release.wait()
        return GuardJudgeEvaluation(
            guard_type="security",
            verdict=GuardJudgeVerdict.INCORRECT,
            score=0.0,
            failure_categories=("potential_false_negative",),
            explanation="The analyzer missed a concern.",
            expected_correction=GuardJudgeExpectedCorrection(
                decision=True,
                category="bullying",
                child_role="target",
                evidence_message_ids=("m1",),
            ),
            evidence_message_ids=("m1",),
            model="judge-model",
            provider="openai",
            prompt_version="judge-prompt-v1",
            assessment_id="assessment-1",
            run_id="judge-run-1",
            run_start_time=NOW.isoformat(),
            latency_ms=15.0,
            total_tokens=300,
        )


class FailingJudge(FakeJudge):
    async def evaluate(self, **kwargs):
        self.events.append("judge-started")
        raise TimeoutError("judge provider timed out")


class FakeDelivery:
    def __init__(self, events: list[str]) -> None:
        self.events = events

    async def evaluate_committed(self, *, assessment, assessment_id: str) -> str:
        self.events.append("alert-evaluated")
        return "scheduled"

    async def reconcile_pending(self, *, limit: int) -> int:
        return 0

    async def mark_evaluation_failed(self, *, assessment_id: str, error: str) -> None:
        raise AssertionError("judge failure must not affect delivery")


class FakeAnnotationQueues:
    def __init__(self) -> None:
        self.items = AsyncMock()


class FakeTracing:
    def __init__(self) -> None:
        self.feedback = []
        self.annotation_queues = FakeAnnotationQueues()

    def create_feedback(self, **kwargs) -> None:
        self.feedback.append(kwargs)


class FailingTracing(FakeTracing):
    def create_feedback(self, **kwargs) -> None:
        raise RuntimeError("LangSmith unavailable")


@pytest.mark.asyncio
async def test_judge_runs_after_alert_path_and_queues_potential_missed_case(
    monkeypatch,
) -> None:
    import echo_v2.services.guard_simple_worker as worker_module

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
    judge_evaluations = InMemoryGuardJudgeEvaluationRepository()
    events: list[str] = []
    release = asyncio.Event()
    judge = FakeJudge(events, release)
    tracing = FakeTracing()
    monkeypatch.setattr(worker_module, "tracing_client", tracing)
    worker = GuardSimpleAnalysisWorker(
        state_repo=states,
        processor=FakeProcessor(),
        commit_repo=InMemoryGuardSimpleAssessmentCommitRepository(
            states,
            assessments,
            InMemoryParentAttentionDeliveryOutcomeRepository(),
            judge_evaluations=judge_evaluations,
        ),
        users=FakeUsers(),
        delivery=FakeDelivery(events),
        security_judge=judge,
        judge_evaluations=judge_evaluations,
        potential_missed_queue_id="missed-queue",
        disagreement_queue_id="disagreement-queue",
        random_audit_queue_id="audit-queue",
        langsmith_project_id="project-id",
    )

    assert await worker.run_once()
    assert events[0] == "alert-evaluated"
    await asyncio.wait_for(_wait_until_judge_started(events), timeout=1)
    assert events == ["alert-evaluated", "judge-started"]
    assert judge.kwargs is not None
    assert judge.kwargs["analyzer_output"]["parent_should_know"] is False
    assert judge.kwargs["serialized_input"]
    release.set()
    await worker.drain_judge_tasks()
    assert await worker.run_once()
    await worker.drain_judge_tasks()

    assert tracing.feedback[0]["key"] == "guard_security_judge_verdict"
    tracing.annotation_queues.items.create.assert_awaited_once()
    assert (
        tracing.annotation_queues.items.create.await_args.kwargs["queue_id"]
        == "missed-queue"
    )


@pytest.mark.asyncio
async def test_judge_job_preparation_failure_does_not_block_assessment_or_alert(
    monkeypatch,
) -> None:
    import echo_v2.services.guard_simple_worker as worker_module

    monkeypatch.setattr(
        worker_module,
        "serialize_production_input",
        lambda **kwargs: (_ for _ in ()).throw(RuntimeError("serialization failed")),
    )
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
    outbox = InMemoryGuardJudgeEvaluationRepository()
    events: list[str] = []
    worker = GuardSimpleAnalysisWorker(
        state_repo=states,
        processor=FakeProcessor(),
        commit_repo=InMemoryGuardSimpleAssessmentCommitRepository(
            states,
            assessments,
            InMemoryParentAttentionDeliveryOutcomeRepository(),
            judge_evaluations=outbox,
        ),
        users=FakeUsers(),
        delivery=FakeDelivery(events),
        security_judge=FakeJudge(events, asyncio.Event()),
        judge_evaluations=outbox,
    )

    assert await worker.run_once()
    assert events == ["alert-evaluated"]
    assert len(assessments.assessments) == 1
    assert outbox.jobs == []


@pytest.mark.asyncio
async def test_provider_failure_does_not_block_assessment_or_alert_delivery() -> None:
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
    outbox = InMemoryGuardJudgeEvaluationRepository()
    events: list[str] = []
    judge = FailingJudge(events, asyncio.Event())
    worker = GuardSimpleAnalysisWorker(
        state_repo=states,
        processor=FakeProcessor(),
        commit_repo=InMemoryGuardSimpleAssessmentCommitRepository(
            states,
            assessments,
            InMemoryParentAttentionDeliveryOutcomeRepository(),
            judge_evaluations=outbox,
        ),
        users=FakeUsers(),
        delivery=FakeDelivery(events),
        security_judge=judge,
        judge_evaluations=outbox,
    )

    assert await worker.run_once()
    assert events[0] == "alert-evaluated"
    await asyncio.wait_for(_wait_until_judge_started(events), timeout=1)
    await worker.drain_judge_tasks()
    assert len(assessments.assessments) == 1
    assert outbox.jobs[0].status == "pending"


@pytest.mark.asyncio
async def test_judge_result_database_failure_does_not_block_alerts() -> None:
    class FailingSaveRepository(InMemoryGuardJudgeEvaluationRepository):
        async def save_judgment(self, *args, **kwargs):
            raise RuntimeError("judge results database unavailable")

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
    outbox = FailingSaveRepository()
    events: list[str] = []
    release = asyncio.Event()
    release.set()
    worker = GuardSimpleAnalysisWorker(
        state_repo=states,
        processor=FakeProcessor(),
        commit_repo=InMemoryGuardSimpleAssessmentCommitRepository(
            states,
            assessments,
            InMemoryParentAttentionDeliveryOutcomeRepository(),
            judge_evaluations=outbox,
        ),
        users=FakeUsers(),
        delivery=FakeDelivery(events),
        security_judge=FakeJudge(events, release),
        judge_evaluations=outbox,
    )

    assert await worker.run_once()
    await worker.drain_judge_tasks()
    assert events[0] == "alert-evaluated"
    assert len(assessments.assessments) == 1
    assert outbox.jobs[0].status == "pending"


@pytest.mark.asyncio
async def test_langsmith_failure_keeps_evaluation_retryable_without_alert_effects(
    monkeypatch,
) -> None:
    import echo_v2.services.guard_simple_worker as worker_module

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
    outbox = InMemoryGuardJudgeEvaluationRepository()
    events: list[str] = []
    release = asyncio.Event()
    release.set()
    judge = FakeJudge(events, release)
    tracing = FailingTracing()
    tracing.annotation_queues.items.create = AsyncMock(
        side_effect=RuntimeError("LangSmith down")
    )
    monkeypatch.setattr(worker_module, "tracing_client", tracing)
    worker = GuardSimpleAnalysisWorker(
        state_repo=states,
        processor=FakeProcessor(),
        commit_repo=InMemoryGuardSimpleAssessmentCommitRepository(
            states,
            assessments,
            InMemoryParentAttentionDeliveryOutcomeRepository(),
            judge_evaluations=outbox,
        ),
        users=FakeUsers(),
        delivery=FakeDelivery(events),
        security_judge=judge,
        judge_evaluations=outbox,
        potential_missed_queue_id="missed-queue",
    )

    assert await worker.run_once()
    await worker.drain_judge_tasks()
    assert await worker.run_once()
    await worker.drain_judge_tasks()
    assert events[0] == "alert-evaluated"
    assert len(assessments.assessments) == 1
    assert outbox.jobs[0].judge_result is not None
    assert outbox.jobs[0].status == "queue_pending"
    assert len([event for event in events if event == "judge-started"]) == 1


def _make_worker_for_helper_tests(
    *,
    outbox: InMemoryGuardJudgeEvaluationRepository | None = None,
    judge: FakeJudge | None = None,
    pipeline_events=None,
    daily_cost_limit_usd: float | None = 10.0,
    security_sample_rate: float = 1.0,
    judge_job_lease_seconds: int = 300,
    judge_retention_days: int = 30,
) -> GuardSimpleAnalysisWorker:
    states = InMemoryGuardChatStateRepository()
    repository = outbox or InMemoryGuardJudgeEvaluationRepository()
    return GuardSimpleAnalysisWorker(
        state_repo=states,
        processor=FakeProcessor(),
        commit_repo=InMemoryGuardSimpleAssessmentCommitRepository(
            states,
            InMemoryGuardSimpleAssessmentRepository(),
            InMemoryParentAttentionDeliveryOutcomeRepository(),
            judge_evaluations=repository,
        ),
        users=FakeUsers(),
        delivery=FakeDelivery([]),
        security_judge=judge,
        judge_evaluations=repository,
        pipeline_events=pipeline_events,
        daily_cost_limit_usd=daily_cost_limit_usd,
        security_judge_sample_rate=security_sample_rate,
        judge_job_lease_seconds=judge_job_lease_seconds,
        judge_retention_days=judge_retention_days,
    )


@pytest.mark.asyncio
async def test_judge_job_payload_uses_current_serializer_and_skips_ineligible_inputs() -> (
    None
):
    from echo_v2.services.guard_conversation_payload import serialize_production_input
    from echo_v2.services.guard_simple_worker import _sampled

    processor = FakeProcessor()
    prepared = await processor.process_with_context()
    outbox = InMemoryGuardJudgeEvaluationRepository()
    worker = _make_worker_for_helper_tests(
        outbox=outbox, judge=FakeJudge([], asyncio.Event())
    )
    valid = worker._make_judge_job(
        guard_type="security",
        judge=worker._security_judge,
        sample_rate=1.0,
        assessment=prepared.security_assessment,
        conversation=prepared.security_conversation,
        sample_key="sample",
    )
    assert valid is not None
    assert valid.serialized_input == serialize_production_input(
        prepared.security_conversation, guard_type="security"
    )
    assert valid.analyzer_output["model"] == "production-model"
    assert (
        worker._make_judge_job(
            guard_type="security",
            judge=None,
            sample_rate=1.0,
            assessment=prepared.security_assessment,
            conversation=prepared.security_conversation,
            sample_key="sample",
        )
        is None
    )
    assert (
        worker._make_judge_job(
            guard_type="security",
            judge=worker._security_judge,
            sample_rate=0.0,
            assessment=prepared.security_assessment,
            conversation=prepared.security_conversation,
            sample_key="sample",
        )
        is None
    )
    assert (
        worker._make_judge_job(
            guard_type="security",
            judge=worker._security_judge,
            sample_rate=1.0,
            assessment=replace(
                prepared.security_assessment, diagnostics={"llm_skipped": True}
            ),
            conversation=prepared.security_conversation,
            sample_key="sample",
        )
        is None
    )
    assert not _sampled("sample", "security", 0.0)
    assert _sampled("sample", "security", 1.0)


@pytest.mark.asyncio
async def test_worker_configuration_and_telemetry_fail_closed() -> None:
    from echo_v2.services.guard_simple_worker import _sampled

    processor = FakeProcessor()
    states = InMemoryGuardChatStateRepository()
    commit = InMemoryGuardSimpleAssessmentCommitRepository(
        states, InMemoryGuardSimpleAssessmentRepository()
    )
    for kwargs, message in (
        ({"security_judge_sample_rate": 1.1}, "sample rates"),
        ({"daily_cost_limit_usd": -1}, "daily_cost_limit_usd"),
        ({"judge_job_lease_seconds": 0}, "lease"),
        ({"judge_retention_days": 0}, "retention"),
    ):
        with pytest.raises(ValueError, match=message):
            GuardSimpleAnalysisWorker(
                state_repo=states,
                processor=processor,
                commit_repo=commit,
                users=FakeUsers(),
                **kwargs,
            )

    class FailingEvents:
        async def record(self, event):
            raise RuntimeError("telemetry storage unavailable")

    worker = _make_worker_for_helper_tests(pipeline_events=FailingEvents())
    await worker._record_event(SimpleNamespace(event_name="guard.judge.test"))
    assert not _sampled("x", "security", -1.0)


@pytest.mark.asyncio
async def test_retention_sweep_is_throttled_and_failure_retryable() -> None:
    outbox = InMemoryGuardJudgeEvaluationRepository()
    worker = _make_worker_for_helper_tests(outbox=outbox)
    assert await worker.cleanup_judge_evaluations() == 0
    assert worker._last_judge_retention_sweep is not None
    assert await worker.cleanup_judge_evaluations() == 0

    class BrokenOutbox(InMemoryGuardJudgeEvaluationRepository):
        async def cleanup_terminal_before(self, **kwargs):
            raise RuntimeError("cleanup unavailable")

    retryable = _make_worker_for_helper_tests(outbox=BrokenOutbox())
    assert await retryable.cleanup_judge_evaluations() == 0
    assert retryable._last_judge_retention_sweep is None
    assert await _make_worker_for_helper_tests().cleanup_judge_evaluations() == 0


async def _wait_until_judge_started(events: list[str]) -> None:
    while "judge-started" not in events:
        await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_disabled_judges_do_not_change_existing_processor_contract() -> None:
    class LegacyProcessor:
        async def process(self, **kwargs):
            return SafetyAssessment(
                parent_should_know=False,
                child_role=ChildRole.PARTICIPANT,
                summary="Nothing found.",
                evidence_message_ids=(),
                reason="No concern.",
                child_user_id=kwargs["child_user_id"],
                connection_id=kwargs["connection_id"],
                chat_id=kwargs["chat_id"],
                created_at=NOW,
            )

    states = InMemoryGuardChatStateRepository()
    await states.upsert_on_message(
        child_user_id="child",
        chat_id="chat@c.us",
        observed_at=NOW,
        next_analysis_at=NOW,
        pending_since=NOW,
        connection_id="connection",
    )
    worker = GuardSimpleAnalysisWorker(
        state_repo=states,
        processor=LegacyProcessor(),
        commit_repo=InMemoryGuardSimpleAssessmentCommitRepository(
            states, InMemoryGuardSimpleAssessmentRepository()
        ),
        users=FakeUsers(),
    )
    assert await worker.run_once()
