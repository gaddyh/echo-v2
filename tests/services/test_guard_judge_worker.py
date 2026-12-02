"""Worker integration tests for asynchronous Guard judge evaluation."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from echo_v2.domain.guard_judge_evaluation import (
    GuardJudgeEvaluation,
    GuardJudgeExpectedCorrection,
    GuardJudgeJobPayload,
    GuardJudgeOutboxJob,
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
from echo_v2.services.evaluation_publisher import EvaluationCaseExpired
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


class FakeEvaluationPublisher:
    enabled = True

    def __init__(self, *, fail: bool = False, error: Exception | None = None) -> None:
        self.calls: list[tuple[str, str]] = []
        self.fail = fail
        self.error = error

    def can_publish_timestamp(self, _timestamp: datetime) -> bool:
        return True

    async def publish_guard_judgment(self, *, job, queue_id: str) -> tuple[str, str]:
        if self.error is not None:
            raise self.error
        if self.fail:
            raise RuntimeError("LangSmith unavailable")
        self.calls.append((job.assessment_id, queue_id))
        return "evaluation-run-1", NOW.isoformat()


@pytest.mark.asyncio
async def test_judge_runs_after_alert_path_and_queues_potential_missed_case() -> None:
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
    publisher = FakeEvaluationPublisher()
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
        evaluation_publisher=publisher,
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

    assert publisher.calls == [("guard-simple-1", "missed-queue")]
    assert judge_evaluations.jobs[0].judge_run_id == "judge-run-1"
    assert judge_evaluations.jobs[0].evaluation_run_id == "evaluation-run-1"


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
async def test_evaluation_publisher_failure_keeps_retryable_without_alert_effects() -> (
    None
):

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
    publisher = FakeEvaluationPublisher(fail=True)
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
        evaluation_publisher=publisher,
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


def test_guard_judge_worker_serializes_exposure_and_role_types() -> None:
    from echo_v2.domain.guard_exposure import ExposureAssessment
    from echo_v2.services.guard_exposure_analyzer import (
        _SYSTEM_PROMPT as exposure_policy,
    )
    from echo_v2.services.guard_simple_analyzer import _SYSTEM_PROMPT as security_policy
    from echo_v2.services.guard_simple_worker import (
        _assessment_output,
        _json_safe,
        _production_policy,
        _sampled,
    )

    security = FakeProcessor().assessment
    exposure = ExposureAssessment(
        significant_exposure=False,
        category=None,
        summary="סיכום",
        evidence_message_ids=(),
        reason="reason",
        model="exposure-model",
        prompt_version="exposure-prompt",
        analyzer_version="exposure-version",
    )
    assert _assessment_output(security, "security")["child_role"] == "participant"
    assert _assessment_output(exposure, "exposure")["category"] is None
    with pytest.raises(TypeError, match="Security judge"):
        _assessment_output(exposure, "security")
    with pytest.raises(TypeError, match="Exposure judge"):
        _assessment_output(security, "exposure")
    assert _production_policy("security") == security_policy
    assert _production_policy("exposure") == exposure_policy
    assert _json_safe({"role": ChildRole.TARGET, "at": NOW}) == {
        "role": "target",
        "at": NOW.isoformat(),
    }
    assert _json_safe((ChildRole.UNKNOWN,)) == ["unknown"]
    assert _sampled("sample-key", "security", 0.47) == _sampled(
        "sample-key", "security", 0.47
    )


def _make_worker_for_helper_tests(
    *,
    outbox: InMemoryGuardJudgeEvaluationRepository | None = None,
    judge: FakeJudge | None = None,
    pipeline_events=None,
    evaluation_publisher=None,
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
        evaluation_publisher=evaluation_publisher,
        daily_cost_limit_usd=daily_cost_limit_usd,
        security_judge_sample_rate=security_sample_rate,
        judge_job_lease_seconds=judge_job_lease_seconds,
        judge_retention_days=judge_retention_days,
    )


class ExpiredEvaluationPublisher:
    enabled = True

    async def publish_guard_judgment(self, **_kwargs):
        raise EvaluationCaseExpired("expired")


@pytest.mark.asyncio
async def _claimed_security_job(
    repository: InMemoryGuardJudgeEvaluationRepository,
    judge: FakeJudge,
) -> GuardJudgeOutboxJob:
    worker = _make_worker_for_helper_tests(outbox=repository, judge=judge)
    prepared = await FakeProcessor().process_with_context()
    job_payload = worker._make_judge_job(
        guard_type="security",
        judge=judge,
        sample_rate=1.0,
        assessment=prepared.security_assessment,
        conversation=prepared.security_conversation,
        sample_key="claim-helper",
    )
    assert job_payload is not None
    await repository.enqueue(
        child_user_id="child", assessment_id="assessment", payload=job_payload
    )
    [job] = await repository.claim_due()
    return job


@pytest.mark.asyncio
@pytest.mark.asyncio
async def test_worker_run_once_isolates_chat_errors_and_excludes_configured_chats() -> (
    None
):
    states = InMemoryGuardChatStateRepository()
    for chat_id in ("excluded@c.us", "fails@c.us"):
        await states.upsert_on_message(
            child_user_id="child",
            chat_id=chat_id,
            observed_at=NOW,
            next_analysis_at=NOW,
            pending_since=NOW,
            connection_id="connection",
        )

    attempted: list[str] = []

    class FailingProcessor:
        async def process(self, **kwargs):
            attempted.append(kwargs["chat_id"])
            raise RuntimeError("synthetic analyzer failure")

    worker = GuardSimpleAnalysisWorker(
        state_repo=states,
        processor=FailingProcessor(),
        commit_repo=InMemoryGuardSimpleAssessmentCommitRepository(
            states, InMemoryGuardSimpleAssessmentRepository()
        ),
        users=FakeUsers(),
        excluded_chat_ids={"excluded@c.us"},
    )
    assert await worker.run_once()
    assert attempted == ["fails@c.us"]


@pytest.mark.asyncio
async def test_judge_worker_skips_jobs_when_configuration_changed() -> None:
    outbox = InMemoryGuardJudgeEvaluationRepository()
    configured = FakeJudge([], asyncio.Event())
    job = await _claimed_security_job(outbox, configured)
    worker = _make_worker_for_helper_tests(outbox=outbox, judge=None)

    await worker._evaluate_judge_job(job)

    assert outbox.jobs[0].status == "skipped"


@pytest.mark.asyncio
async def test_judge_worker_defers_jobs_when_daily_budget_is_exhausted() -> None:
    outbox = InMemoryGuardJudgeEvaluationRepository()
    events: list[str] = []
    judge = FakeJudge(events, asyncio.Event())
    job = await _claimed_security_job(outbox, judge)
    worker = _make_worker_for_helper_tests(
        outbox=outbox, judge=judge, daily_cost_limit_usd=0.0
    )

    await worker._evaluate_judge_job(job)

    assert outbox.jobs[0].status == "pending"
    assert outbox.jobs[0].next_attempt_at is not None
    assert outbox.jobs[0].next_attempt_at.date() > NOW.date()
    assert events == []


@pytest.mark.asyncio
async def test_saved_judge_result_without_queue_metadata_completes_without_model_call() -> (
    None
):
    outbox = InMemoryGuardJudgeEvaluationRepository()
    judge = FakeJudge([], asyncio.Event())
    job = await _claimed_security_job(outbox, judge)
    outbox._update(
        job.id,
        judge_result={"verdict": "correct", "score": 1.0},
        judge_run_id=None,
        judge_run_start_time=None,
        queue_id=None,
        status="queue_pending",
        lease_expires_at=None,
        lease_token=None,
    )
    [queue_job] = await outbox.claim_due()
    worker = _make_worker_for_helper_tests(outbox=outbox, judge=judge)

    await worker._evaluate_judge_job(queue_job)

    assert outbox.jobs[0].status == "completed"
    assert judge.events == []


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
async def test_expired_publication_candidate_is_skipped_without_retries() -> None:
    events: list[str] = []
    release = asyncio.Event()
    release.set()
    judge = FakeJudge(events, release)
    repository = InMemoryGuardJudgeEvaluationRepository()
    worker = _make_worker_for_helper_tests(
        outbox=repository,
        judge=judge,
        evaluation_publisher=ExpiredEvaluationPublisher(),
    )
    job = await _claimed_security_job(repository, judge)
    saved = await repository.save_judgment(
        job.id,
        lease_token=job.lease_token or "",
        result={"verdict": "incorrect", "score": 0.0},
        judge_model="judge-model",
        judge_provider="openai",
        judge_run_id="judge-run",
        judge_run_start_time=NOW.isoformat(),
        latency_ms=1,
        prompt_tokens=None,
        completion_tokens=None,
        total_tokens=None,
        estimated_cost_usd=None,
        price_version=None,
        queue_id="queue-id",
    )
    assert saved
    [queue_job] = await repository.claim_due()
    await worker._route_saved_judgment(queue_job)
    assert repository.jobs[0].status == "skipped"
    assert repository.jobs[0].judge_run_id == "judge-run"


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
    terminal = InMemoryGuardJudgeEvaluationRepository()
    await terminal.enqueue(
        child_user_id="child",
        assessment_id="old-assessment",
        payload=GuardJudgeJobPayload(
            guard_type="security",
            serialized_input='{"messages":[]}',
            analyzer_output={},
            analyzer_model="analyzer",
            analyzer_prompt_version="prompt",
            analyzer_version="version",
            analyzer_policy="policy",
            context_hash="hash",
            judge_prompt_version="judge-prompt",
            judge_model="judge-model",
            judge_provider="openai",
        ),
    )
    terminal._update(
        "judge-job-1",
        status="completed",
        created_at=NOW - timedelta(days=31),
    )
    sweeper = _make_worker_for_helper_tests(outbox=terminal)
    assert await sweeper.cleanup_judge_evaluations() == 1
    assert await sweeper.cleanup_judge_evaluations() == 0
    assert await _make_worker_for_helper_tests().cleanup_judge_evaluations() == 0


@pytest.mark.asyncio
async def test_worker_task_completion_logging_and_drain_cancellation() -> None:
    worker = _make_worker_for_helper_tests()

    async def wait_forever() -> None:
        await asyncio.Event().wait()

    blocked = asyncio.create_task(wait_forever())
    worker._judge_tasks.add(blocked)
    await worker.drain_judge_tasks(timeout_seconds=0.001)
    assert blocked.cancelled()

    async def fail() -> None:
        raise RuntimeError("unhandled test task")

    failed = asyncio.create_task(fail())
    await asyncio.gather(failed, return_exceptions=True)
    worker._judge_tasks.add(failed)
    worker._judge_task_done(failed)
    assert failed not in worker._judge_tasks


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
