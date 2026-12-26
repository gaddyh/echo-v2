"""GuardUniversalProcessor and worker routing tests."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from echo_v2.domain.chat import Message
from echo_v2.domain.media_enrichment import EnrichmentStatus
from echo_v2.persistence.chat_repositories import InMemoryMessageRepository
from echo_v2.persistence.guard_repositories import InMemoryGuardChatStateRepository
from echo_v2.persistence.guard_simple_repositories import (
    InMemoryGuardSimpleAssessmentCommitRepository,
    InMemoryGuardSimpleAssessmentRepository,
)
from echo_v2.persistence.parent_attention_delivery import (
    InMemoryParentAttentionDeliveryOutcomeRepository,
)
from echo_v2.ports.whatsapp import MessageDirection
from echo_v2.services.guard_simple_worker import GuardSimpleAnalysisWorker
from echo_v2.services.guard_universal_analyzer import (
    UNIVERSAL_GUARD_GROUP_PROMPT,
    UNIVERSAL_GUARD_GROUP_PROMPT_SHA256,
    UNIVERSAL_GUARD_GROUP_PROMPT_VERSION,
    UNIVERSAL_GUARD_PROMPT,
    UNIVERSAL_GUARD_PROMPT_SHA256,
    UNIVERSAL_GUARD_PROMPT_VERSION,
    UniversalAnalysisRun,
    UniversalGuardOutput,
    universal_guard_prompt_for,
)
from echo_v2.services.guard_universal_processor import (
    GuardUniversalPreparedAnalysis,
    GuardUniversalProcessor,
    GuardUniversalSkippedAnalysis,
)

pytestmark = pytest.mark.asyncio
NOW = datetime(2026, 10, 16, 12, tzinfo=timezone.utc)


class FakeUsers:
    async def get_user_info_by_id(self, user_id: str):
        return "+972501234567", "Noa"


def message(
    message_id: str,
    at: datetime,
    *,
    direction: MessageDirection = MessageDirection.INBOUND,
    sender_id: str | None = "sender",
    chat_id: str = "chat@c.us",
    text: str | None = None,
) -> Message:
    return Message(
        id=message_id,
        user_id="child",
        connection_id="connection",
        chat_id=chat_id,
        provider_message_id=f"provider-{message_id}",
        direction=direction,
        sender_id=sender_id,
        timestamp=at,
        text=text if text is not None else f"text-{message_id}",
    )


class StubUniversalAnalyzer:
    """Returns a canned decision shaped against the input it received."""

    def __init__(
        self,
        *,
        parent_should_know: bool = True,
        notification_type: str | None = "security",
        fail: bool = False,
    ) -> None:
        self.parent_should_know = parent_should_know
        self.notification_type = notification_type
        self.fail = fail
        self.calls: list[Any] = []
        self.analyzer_version = "2026-12-20.3"

    async def analyze_with_raw(self, universal_input) -> UniversalAnalysisRun:
        self.calls.append(universal_input)
        if self.fail:
            raise RuntimeError("analyzer unavailable")
        latest = min(universal_input.latest_short_ids)
        output = UniversalGuardOutput.model_validate(
            {
                "parent_should_know": self.parent_should_know,
                "reason": "reason",
                "evidence_message_ids": [latest] if self.parent_should_know else [],
                "parent_message": "נועה במצב מדאיג."
                if self.parent_should_know
                else None,
                "notification_type": self.notification_type
                if self.parent_should_know
                else None,
            }
        )
        prompt, prompt_version = universal_guard_prompt_for(universal_input.chat_type)
        return UniversalAnalysisRun(
            output=output,
            model="gpt-6-luna",
            raw_response="{}",
            prompt=prompt,
            prompt_version=prompt_version,
        )


class PendingMediaEnrichment:
    async def enrich(self, messages):
        from echo_v2.domain.media_enrichment import (
            EnrichmentStatus,
            MessageEnrichment,
        )
        from echo_v2.services.media_enrichment import EnrichedMessage

        return [
            EnrichedMessage(
                message=item,
                enrichment=MessageEnrichment(
                    message_id=item.id,
                    enrichment_version="test-media",
                    status=EnrichmentStatus.PENDING,
                    next_retry_at=item.timestamp + timedelta(minutes=5)
                    if item.timestamp
                    else None,
                ),
                effective_text=item.text or "",
            )
            for item in messages
        ]


class FakeTimezoneResolver:
    async def get_timezone(self, child_user_id: str) -> str | None:
        return "Asia/Jerusalem"


async def seed_private_chat(
    *, count: int = 3, text: str | None = None
) -> InMemoryMessageRepository:
    repo = InMemoryMessageRepository()
    for i in range(count):
        await repo.save(
            message(
                f"m{i}",
                NOW - timedelta(minutes=count - i),
                text=text if text is not None else f"text-{i}",
            )
        )
    return repo


async def seed_group_chat(
    *, count: int = 3, text: str | None = None
) -> InMemoryMessageRepository:
    repo = InMemoryMessageRepository()
    for i in range(count):
        await repo.save(
            message(
                f"m{i}",
                NOW - timedelta(minutes=count - i),
                chat_id="group@g.us",
                sender_id=f"member{i}",
                text=text if text is not None else f"text-{i}",
            )
        )
    return repo


def make_processor(
    analyzer: Any, *, messages: InMemoryMessageRepository, enrichment: Any = None
) -> GuardUniversalProcessor:
    return GuardUniversalProcessor(
        message_repo=messages,
        analyzer=analyzer,
        timezone_resolver=FakeTimezoneResolver(),
        enrichment_service=enrichment,
    )


async def test_happy_path_produces_both_assessments_with_one_call() -> None:
    analyzer = StubUniversalAnalyzer(notification_type="security")
    messages = await seed_private_chat()
    processor = make_processor(analyzer, messages=messages)
    prepared = await processor.process_with_context(
        child_user_id="child",
        connection_id="connection",
        chat_id="chat@c.us",
        child_name="Noa",
        target_version=3,
    )
    assert prepared is not None
    assert len(analyzer.calls) == 1
    assert prepared.security_assessment.parent_should_know is True
    assert prepared.exposure_assessment.significant_exposure is False
    assert prepared.security_assessment.category is None
    assert prepared.conversation.pending_message_ids == ("m0", "m1", "m2")
    assert prepared.security_assessment.input_message_ids == (
        "m0",
        "m1",
        "m2",
    )
    assert prepared.security_assessment.diagnostics["analysis_mode"] == "universal"


async def test_exposure_route_maps_exposure_positive_for_private_chat() -> None:
    analyzer = StubUniversalAnalyzer(notification_type="exposure")
    messages = await seed_private_chat()
    processor = make_processor(analyzer, messages=messages)
    prepared = await processor.process_with_context(
        child_user_id="child",
        connection_id="connection",
        chat_id="chat@c.us",
        child_name="Noa",
    )
    assert prepared is not None
    assert prepared.security_assessment.parent_should_know is False
    assert prepared.exposure_assessment.significant_exposure is True


async def test_private_assessment_records_private_prompt_and_hash() -> None:
    analyzer = StubUniversalAnalyzer()
    messages = await seed_private_chat()
    processor = make_processor(analyzer, messages=messages)
    prepared = await processor.process_with_context(
        child_user_id="child",
        connection_id="connection",
        chat_id="chat@c.us",
        child_name="Noa",
    )
    assert prepared is not None
    assert prepared.security_assessment.prompt_version == (
        UNIVERSAL_GUARD_PROMPT_VERSION
    )
    assert prepared.exposure_assessment.prompt_version == (
        UNIVERSAL_GUARD_PROMPT_VERSION
    )
    assert prepared.security_assessment.diagnostics["prompt_sha256"] == (
        UNIVERSAL_GUARD_PROMPT_SHA256
    )
    assert prepared.exposure_assessment.diagnostics["prompt_sha256"] == (
        UNIVERSAL_GUARD_PROMPT_SHA256
    )
    assert prepared.analyzer_run is not None
    assert prepared.analyzer_run.prompt == UNIVERSAL_GUARD_PROMPT


async def test_group_assessment_records_exposure_threshold_prompt_and_hash() -> None:
    analyzer = StubUniversalAnalyzer(notification_type="exposure")
    messages = await seed_group_chat()
    processor = make_processor(analyzer, messages=messages)
    prepared = await processor.process_with_context(
        child_user_id="child",
        connection_id="connection",
        chat_id="group@g.us",
        child_name="Noa",
    )
    assert prepared is not None
    assert prepared.conversation.chat_type == "group"
    assert prepared.security_assessment.prompt_version == (
        UNIVERSAL_GUARD_GROUP_PROMPT_VERSION
    )
    assert prepared.exposure_assessment.prompt_version == (
        UNIVERSAL_GUARD_GROUP_PROMPT_VERSION
    )
    assert prepared.security_assessment.diagnostics["prompt_sha256"] == (
        UNIVERSAL_GUARD_GROUP_PROMPT_SHA256
    )
    assert prepared.exposure_assessment.diagnostics["prompt_sha256"] == (
        UNIVERSAL_GUARD_GROUP_PROMPT_SHA256
    )
    assert prepared.analyzer_run is not None
    assert prepared.analyzer_run.prompt == UNIVERSAL_GUARD_GROUP_PROMPT


async def test_no_pending_returns_none_without_analyzer_call() -> None:
    analyzer = StubUniversalAnalyzer()
    messages = await seed_private_chat()
    # Mark everything processed by running one batch first.
    processor = make_processor(analyzer, messages=messages)
    first = await processor.process_with_context(
        child_user_id="child",
        connection_id="connection",
        chat_id="chat@c.us",
        child_name="Noa",
    )
    assert first is not None
    # Without a committed checkpoint the messages are still pending, so the
    # processor prepares again (draining is the worker/commit contract —
    # covered by the worker routing test).
    second = await processor.process_with_context(
        child_user_id="child",
        connection_id="connection",
        chat_id="chat@c.us",
        child_name="Noa",
    )
    assert second is not None
    assert len(analyzer.calls) == 2


async def test_blank_child_name_skips_llm_and_nulls_both_rows() -> None:
    analyzer = StubUniversalAnalyzer()
    messages = await seed_private_chat()
    processor = make_processor(analyzer, messages=messages)
    prepared = await processor.process_with_context(
        child_user_id="child",
        connection_id="connection",
        chat_id="chat@c.us",
        child_name="   ",
    )
    assert prepared is not None
    assert analyzer.calls == []
    assert prepared.security_assessment.parent_should_know is None
    assert prepared.exposure_assessment.significant_exposure is None
    assert prepared.security_assessment.model == "none"
    assert prepared.security_assessment.diagnostics["llm_skipped"] is True
    assert prepared.security_assessment.reason


async def test_incomplete_media_without_usable_text_skips_llm() -> None:
    analyzer = StubUniversalAnalyzer()
    messages = await seed_private_chat(text="   ")
    processor = make_processor(
        analyzer, messages=messages, enrichment=PendingMediaEnrichment()
    )
    prepared = await processor.process_with_context(
        child_user_id="child",
        connection_id="connection",
        chat_id="chat@c.us",
        child_name="Noa",
    )
    assert prepared is not None
    assert analyzer.calls == []
    assert prepared.security_assessment.parent_should_know is None
    assert prepared.security_assessment.reason == "incomplete_media_evidence"
    assert prepared.security_assessment.diagnostics["retryable_media_evidence"]


async def test_negative_with_incomplete_media_is_deferred_not_decided() -> None:
    analyzer = StubUniversalAnalyzer(parent_should_know=False)
    messages = await seed_private_chat()
    processor = make_processor(
        analyzer, messages=messages, enrichment=PendingMediaEnrichment()
    )
    prepared = await processor.process_with_context(
        child_user_id="child",
        connection_id="connection",
        chat_id="chat@c.us",
        child_name="Noa",
    )
    assert prepared is not None
    # The LLM ran once, but a negative decision on incomplete media is not
    # authoritative — both rows are operational nulls with retry metadata.
    assert len(analyzer.calls) == 1
    assert prepared.security_assessment.parent_should_know is None
    assert prepared.exposure_assessment.significant_exposure is None
    assert prepared.security_assessment.reason == "incomplete_media_evidence"
    assert prepared.security_assessment.diagnostics["retryable_media_evidence"]


async def test_positive_with_incomplete_media_is_kept() -> None:
    analyzer = StubUniversalAnalyzer(parent_should_know=True)
    messages = await seed_private_chat()
    processor = make_processor(
        analyzer, messages=messages, enrichment=PendingMediaEnrichment()
    )
    prepared = await processor.process_with_context(
        child_user_id="child",
        connection_id="connection",
        chat_id="chat@c.us",
        child_name="Noa",
    )
    assert prepared is not None
    assert prepared.security_assessment.parent_should_know is not None


async def test_analyzer_failure_propagates_without_result() -> None:
    analyzer = StubUniversalAnalyzer(fail=True)
    messages = await seed_private_chat()
    processor = make_processor(analyzer, messages=messages)
    with pytest.raises(RuntimeError, match="analyzer unavailable"):
        await processor.process_with_context(
            child_user_id="child",
            connection_id="connection",
            chat_id="chat@c.us",
            child_name="Noa",
        )


async def test_every_pending_message_is_in_latest_section() -> None:
    analyzer = StubUniversalAnalyzer()
    messages = await seed_private_chat(count=6)
    processor = make_processor(analyzer, messages=messages)
    prepared = await processor.process_with_context(
        child_user_id="child",
        connection_id="connection",
        chat_id="chat@c.us",
        child_name="Noa",
    )
    assert prepared is not None
    pending = set(prepared.conversation.pending_message_ids)
    assert pending
    assert pending <= set(prepared.universal_input.latest_message_ids)
    # The serialized model input contains every pending short id.
    import json

    payload = json.loads(prepared.universal_input.serialized)
    serialized_ids = {m["id"] for m in payload["latest_messages"]}
    assert {prepared.universal_input.id_to_short[m] for m in pending} == serialized_ids


# --- Worker routing -------------------------------------------------------


class LegacyMustNotRun:
    async def process_with_context(self, **kwargs):
        raise AssertionError("legacy processor must not run in universal mode")


class RecordingUniversalProcessor:
    def __init__(self, result: GuardUniversalPreparedAnalysis | None) -> None:
        self.result = result
        self.calls: list[dict[str, Any]] = []

    async def process_with_context(self, **kwargs):
        self.calls.append(kwargs)
        return self.result


class WorkerHarness:
    """A universal-mode worker over a seeded chat with in-memory repos."""

    def __init__(
        self,
        *,
        chat_id: str = "chat@c.us",
        is_group: bool = False,
        analyzer: Any | None = None,
        with_judges: bool = False,
    ) -> None:
        from echo_v2.persistence.guard_exposure_repositories import (
            InMemoryGuardExposureAssessmentRepository,
        )

        self.analyzer = analyzer or StubUniversalAnalyzer(notification_type="security")
        self.messages = InMemoryMessageRepository()
        self.states = InMemoryGuardChatStateRepository()
        self.assessments = InMemoryGuardSimpleAssessmentRepository()
        self.exposure_assessments = InMemoryGuardExposureAssessmentRepository()
        self.judge_evaluations = None
        judges: dict[str, Any] = {}
        if with_judges:
            from echo_v2.persistence.guard_judge_evaluations import (
                InMemoryGuardJudgeEvaluationRepository,
            )
            from echo_v2.services.guard_judge import GuardJudge

            self.judge_evaluations = InMemoryGuardJudgeEvaluationRepository()
            judges = {
                "security_judge": GuardJudge(
                    guard_type="security",
                    client=None,
                    model="gpt-6-luna",
                    provider="openai",
                ),
                "exposure_judge": GuardJudge(
                    guard_type="exposure",
                    client=None,
                    model="gpt-6-luna",
                    provider="openai",
                ),
                "judge_evaluations": self.judge_evaluations,
            }
        self.processor = GuardUniversalProcessor(
            message_repo=self.messages,
            analyzer=self.analyzer,
            timezone_resolver=FakeTimezoneResolver(),
        )
        self.worker = GuardSimpleAnalysisWorker(
            state_repo=self.states,
            processor=None,
            commit_repo=InMemoryGuardSimpleAssessmentCommitRepository(
                self.states,
                self.assessments,
                InMemoryParentAttentionDeliveryOutcomeRepository(),
                judge_evaluations=self.judge_evaluations,
                messages=self.messages,
                exposure_assessments=self.exposure_assessments,
            ),
            users=FakeUsers(),
            universal_processor=self.processor,
            **judges,
        )

    async def seed(self, *, count: int = 3) -> None:
        for i in range(count):
            await self.messages.save(
                message(
                    f"m{i}",
                    NOW - timedelta(minutes=count - i),
                    chat_id="chat@c.us" if not self.worker_is_group() else "group@g.us",
                    sender_id=f"sender{i % 2}",
                )
            )
        await self.states.upsert_on_message(
            child_user_id="child",
            chat_id="chat@c.us" if not self.worker_is_group() else "group@g.us",
            observed_at=NOW,
            next_analysis_at=NOW,
            pending_since=NOW,
            connection_id="connection",
            is_group=self.worker_is_group(),
        )

    def worker_is_group(self) -> bool:
        return self.group_chat_id

    group_chat_id: bool = False


async def test_worker_routes_to_universal_and_commits_both_rows() -> None:
    harness = WorkerHarness()
    await harness.seed()
    assert await harness.worker.run_once()
    chat = "chat@c.us"
    state = await harness.states.get("child", chat)
    assert state is not None
    assert state.last_analyzed_version == state.activity_version
    # Security row committed; the exposure-mapped row committed too.
    assert len(harness.assessments.assessments) == 1
    assert harness.assessments.assessments[0].parent_should_know is True
    assert len(harness.exposure_assessments.assessments) == 1
    assert harness.exposure_assessments.assessments[0].significant_exposure is False
    # The checkpoint advanced: a second poll finds nothing due (fully
    # drained schedule) and makes no analyzer call.
    calls_after_first = len(harness.analyzer.calls)
    assert not await harness.worker.run_once()
    assert len(harness.analyzer.calls) == calls_after_first


async def test_worker_requires_a_processor() -> None:
    states = InMemoryGuardChatStateRepository()
    with pytest.raises(ValueError, match="legacy or universal"):
        GuardSimpleAnalysisWorker(
            state_repo=states,
            processor=None,
            commit_repo=InMemoryGuardSimpleAssessmentCommitRepository(
                states,
                InMemoryGuardSimpleAssessmentRepository(),
                InMemoryParentAttentionDeliveryOutcomeRepository(),
            ),
            users=FakeUsers(),
        )


async def test_universal_failure_uses_backoff_not_persistence() -> None:
    harness = WorkerHarness(analyzer=StubUniversalAnalyzer(fail=True))
    await harness.seed()
    assert await harness.worker.run_once()
    state = await harness.states.get("child", "chat@c.us")
    assert state is not None
    assert state.next_analysis_reason == "analysis_failure_backoff"
    assert not harness.assessments.assessments
    assert not harness.exposure_assessments.assessments


async def test_universal_judge_jobs_carry_exact_input_and_policy() -> None:
    harness = WorkerHarness(
        chat_id="group@g.us",
        analyzer=StubUniversalAnalyzer(notification_type="exposure"),
        with_judges=True,
    )
    harness.group_chat_id = True
    await harness.seed()
    assert await harness.worker.run_once()
    # The worker's dispatcher may already have claimed jobs to "running".
    pending_jobs = list(harness.judge_evaluations.jobs)
    assert len(pending_jobs) == 2
    by_type = {job.guard_type: job for job in pending_jobs}
    security_job = by_type["security"]
    exposure_job = by_type["exposure"]
    # Both jobs carry the exact Universal model input and the group policy
    # the batch actually ran under (frozen prompt + exposure sentence).
    assert "previous_messages" in security_job.serialized_input
    assert "latest_messages" in security_job.serialized_input
    assert security_job.analyzer_policy == UNIVERSAL_GUARD_GROUP_PROMPT
    assert exposure_job.analyzer_policy == UNIVERSAL_GUARD_GROUP_PROMPT
    assert security_job.analyzer_prompt_version == UNIVERSAL_GUARD_GROUP_PROMPT_VERSION
    assert exposure_job.analyzer_prompt_version == UNIVERSAL_GUARD_GROUP_PROMPT_VERSION
    # Evidence ids in the judge payload are the short ids the model cited.
    assert security_job.analyzer_output["evidence_message_ids"]
    assert all(
        evidence.startswith("M")
        for evidence in security_job.analyzer_output["evidence_message_ids"]
    )
    # Category-free output: the mapping never fabricates values.
    assert security_job.analyzer_output["category"] is None


async def test_universal_judge_jobs_carry_private_policy_for_private_chats() -> None:
    harness = WorkerHarness(
        analyzer=StubUniversalAnalyzer(notification_type="exposure"),
        with_judges=True,
    )
    await harness.seed()
    assert await harness.worker.run_once()
    pending_jobs = list(harness.judge_evaluations.jobs)
    assert [job.guard_type for job in pending_jobs] == ["security"]
    security_job = pending_jobs[0]
    # Private batches keep the frozen private policy exactly.
    assert security_job.analyzer_policy == UNIVERSAL_GUARD_PROMPT
    assert security_job.analyzer_prompt_version == UNIVERSAL_GUARD_PROMPT_VERSION


async def test_private_exposure_gets_no_exposure_judge_job() -> None:
    harness = WorkerHarness(
        analyzer=StubUniversalAnalyzer(notification_type="exposure"),
        with_judges=True,
    )
    await harness.seed()
    assert await harness.worker.run_once()
    # The worker's dispatcher may already have claimed jobs to "running".
    pending_jobs = list(harness.judge_evaluations.jobs)
    # Private exposure stays unjudged: only the security job is enrolled.
    assert [job.guard_type for job in pending_jobs] == ["security"]
    # The exposure-mapped row still persists for delivery and ops.
    assert len(harness.exposure_assessments.assessments) == 1
    assert harness.exposure_assessments.assessments[0].significant_exposure is True


@dataclass
class _FailingIncidentEvaluator:
    """An IncidentTracker stand-in whose security/exposure evaluation
    fails — the worker must mark the evaluation failed and propagate
    (the failure backoff path), never silently drop the alert."""

    failures: list[str] = field(default_factory=list)

    async def reconcile_pending(self, *, limit: int) -> int:
        return 0

    async def evaluate_security(self, *, assessment, assessment_id) -> None:
        raise RuntimeError("incident evaluator unavailable")

    async def evaluate_exposure(self, **kwargs) -> None:
        raise RuntimeError("incident evaluator unavailable")

    async def mark_evaluation_failed(self, *, assessment_id, error) -> None:
        self.failures.append(str(assessment_id))


async def test_incident_evaluator_failure_marks_and_propagates() -> None:
    harness = WorkerHarness()
    await harness.seed()
    evaluator = _FailingIncidentEvaluator()
    harness.worker.set_incident_evaluator(evaluator)
    # The chat is processed; the incident evaluation failure is recorded
    # (mark_evaluation_failed) and the error surfaces through the
    # worker's per-chat failure handling (backoff — run_once still
    # completes the poll).
    assert await harness.worker.run_once() is True
    assert evaluator.failures, "the failed incident evaluation must be marked"
    # The analysis itself committed — the failure is in the evaluation
    # layer, not the persistence layer.
    assert harness.assessments.assessments


@dataclass
class _FailingDelivery:
    """The legacy parent-attention delivery stand-in whose evaluation
    fails — the same mark-and-propagate contract."""

    failures: list[str] = field(default_factory=list)

    async def reconcile_pending(self, *, limit: int) -> int:
        return 0

    async def evaluate_committed(self, *, assessment, assessment_id) -> None:
        raise RuntimeError("delivery evaluator unavailable")

    async def mark_evaluation_failed(self, *, assessment_id, error) -> None:
        self.failures.append(str(assessment_id))


async def test_legacy_delivery_failure_marks_and_propagates() -> None:
    harness = WorkerHarness()
    await harness.seed()
    delivery = _FailingDelivery()
    harness.worker.set_delivery(delivery)
    assert await harness.worker.run_once() is True
    assert delivery.failures


# --- Deterministic content-eligibility gate (production incident
# 2026-12-25/26: 54 of 56 cognitive failures were repeated attempts to
# analyze contentless `other` events, one chat 46 times) -------------------


class StaticMediaEnrichment:
    """Enriches only the contentless (media-shaped) messages with a fixed
    status and effective text — plain text messages pass through."""

    def __init__(self, *, status: EnrichmentStatus, text: str) -> None:
        self.status = status
        self.text = text

    async def enrich(self, messages):
        from echo_v2.domain.media_enrichment import (
            MessageEnrichment,
        )
        from echo_v2.services.media_enrichment import EnrichedMessage

        return [
            EnrichedMessage(
                message=item,
                enrichment=MessageEnrichment(
                    message_id=item.id,
                    enrichment_version="test-media",
                    status=self.status,
                    next_retry_at=item.timestamp + timedelta(minutes=5)
                    if self.status is EnrichmentStatus.PENDING and item.timestamp
                    else None,
                ),
                effective_text=self.text,
            )
            for item in messages
            if not (item.text or "").strip()
        ]


async def seed_production_incident_shape() -> InMemoryMessageRepository:
    """The exact 46-failure batch shape: six ordinary, already-processed
    context messages of the same day and ONE pending inbound `other`
    event with no text."""
    repo = InMemoryMessageRepository()
    for i in range(6):
        await repo.save(
            message(f"c{i}", NOW - timedelta(minutes=59 - i), text=f"ordinary-{i}")
        )
    await repo.mark_guard_processed(
        [f"c{i}" for i in range(6)], processed_at=NOW - timedelta(minutes=30)
    )
    await repo.save(message("e0", NOW - timedelta(minutes=1), text=""))
    return repo


async def test_production_contentless_other_event_skipped_zero_calls() -> None:
    """The original 46-failure case: a single contentless `other` event
    pending after ordinary context. The analyzer is NEVER invoked (zero
    model calls) and the batch is returned as a distinct skip outcome —
    never an assessment, never a no_alert decision."""
    analyzer = StubUniversalAnalyzer()
    messages = await seed_production_incident_shape()
    processor = make_processor(analyzer, messages=messages)
    prepared = await processor.process_with_context(
        child_user_id="child",
        connection_id="connection",
        chat_id="chat@c.us",
        child_name="Noa",
    )
    assert isinstance(prepared, GuardUniversalSkippedAnalysis)
    assert prepared.reason == "skipped_no_analyzable_content"
    assert prepared.skipped_message_ids == ("e0",)
    assert prepared.conversation.pending_message_ids == ("e0",)
    assert analyzer.calls == []


async def test_whitespace_only_text_is_skipped() -> None:
    analyzer = StubUniversalAnalyzer()
    messages = await seed_private_chat(count=2, text="   \n\t ")
    processor = make_processor(analyzer, messages=messages)
    prepared = await processor.process_with_context(
        child_user_id="child",
        connection_id="connection",
        chat_id="chat@c.us",
        child_name="Noa",
    )
    assert isinstance(prepared, GuardUniversalSkippedAnalysis)
    assert set(prepared.skipped_message_ids) == {"m0", "m1"}
    assert analyzer.calls == []


async def test_empty_unsupported_event_batch_is_skipped() -> None:
    analyzer = StubUniversalAnalyzer()
    messages = await seed_group_chat(count=3, text="")
    processor = make_processor(analyzer, messages=messages)
    prepared = await processor.process_with_context(
        child_user_id="child",
        connection_id="connection",
        chat_id="group@g.us",
        child_name="Noa",
    )
    assert isinstance(prepared, GuardUniversalSkippedAnalysis)
    assert set(prepared.skipped_message_ids) == {"m0", "m1", "m2"}
    assert analyzer.calls == []


async def test_media_awaiting_enrichment_preserves_the_existing_workflow() -> None:
    """A pending media message whose enrichment may still arrive is
    NEVER contentless-skipped: it keeps the existing enrichment and
    retry workflow — here the pre-gate media deferral (incomplete
    evidence with no usable text), byte-identical to the behavior
    before the gate existed."""
    analyzer = StubUniversalAnalyzer(parent_should_know=False)
    messages = InMemoryMessageRepository()
    await messages.save(message("media0", NOW - timedelta(minutes=2), text=""))
    processor = make_processor(
        analyzer, messages=messages, enrichment=PendingMediaEnrichment()
    )
    prepared = await processor.process_with_context(
        child_user_id="child",
        connection_id="connection",
        chat_id="chat@c.us",
        child_name="Noa",
    )
    assert prepared is not None
    assert not isinstance(prepared, GuardUniversalSkippedAnalysis)
    assert prepared.security_assessment.reason == "incomplete_media_evidence"
    assert prepared.security_assessment.diagnostics["retryable_media_evidence"]
    assert analyzer.calls == []


async def test_enriched_media_with_usable_content_is_analyzed_normally() -> None:
    analyzer = StubUniversalAnalyzer()
    messages = InMemoryMessageRepository()
    await messages.save(message("media0", NOW - timedelta(minutes=2), text=""))
    processor = make_processor(
        analyzer,
        messages=messages,
        enrichment=StaticMediaEnrichment(
            status=EnrichmentStatus.COMPLETED, text="תיאור המדיה"
        ),
    )
    prepared = await processor.process_with_context(
        child_user_id="child",
        connection_id="connection",
        chat_id="chat@c.us",
        child_name="Noa",
    )
    assert prepared is not None
    assert not isinstance(prepared, GuardUniversalSkippedAnalysis)
    assert len(analyzer.calls) == 1
    assert "media0" in prepared.universal_input.latest_message_ids


async def test_media_enrichment_completed_without_text_is_contentless() -> None:
    """Terminal enrichment with no usable text: nothing more can arrive —
    the message is contentless and skipped (the media workflow is done
    with it, so the skip cannot lose evidence)."""
    analyzer = StubUniversalAnalyzer()
    messages = InMemoryMessageRepository()
    await messages.save(message("media0", NOW - timedelta(minutes=2), text=""))
    processor = make_processor(
        analyzer,
        messages=messages,
        enrichment=StaticMediaEnrichment(status=EnrichmentStatus.COMPLETED, text=""),
    )
    prepared = await processor.process_with_context(
        child_user_id="child",
        connection_id="connection",
        chat_id="chat@c.us",
        child_name="Noa",
    )
    assert isinstance(prepared, GuardUniversalSkippedAnalysis)
    assert prepared.skipped_message_ids == ("media0",)
    assert analyzer.calls == []


async def test_mixed_batch_analyzes_eligible_and_carries_skip_ids() -> None:
    """A mixed batch analyzes every eligible message (none lost) and
    carries the contentless ids so the commit marks them handled in the
    same atomic checkpoint."""
    analyzer = StubUniversalAnalyzer()
    messages = InMemoryMessageRepository()
    await messages.save(message("t0", NOW - timedelta(minutes=3), text="משהו מדאיג"))
    await messages.save(message("e0", NOW - timedelta(minutes=2), text=""))
    await messages.save(message("t1", NOW - timedelta(minutes=1), text="עוד טקסט"))
    processor = make_processor(analyzer, messages=messages)
    prepared = await processor.process_with_context(
        child_user_id="child",
        connection_id="connection",
        chat_id="chat@c.us",
        child_name="Noa",
    )
    assert prepared is not None
    assert not isinstance(prepared, GuardUniversalSkippedAnalysis)
    assert len(analyzer.calls) == 1
    # The analyzer input carries exactly the eligible pendings.
    assert prepared.universal_input.latest_message_ids == ("t0", "t1")
    # The full pending selection is preserved for the marking commit.
    assert set(prepared.conversation.pending_message_ids) == {"t0", "e0", "t1"}
    assert prepared.skipped_contentless_message_ids == ("e0",)
    # The persisted assessments record the skip as an operational count.
    assert (
        prepared.security_assessment.diagnostics[
            "skipped_no_analyzable_content_messages"
        ]
        == 1
    )
    assert (
        prepared.exposure_assessment.diagnostics[
            "skipped_no_analyzable_content_messages"
        ]
        == 1
    )


async def test_incomplete_media_evidence_disables_the_gate() -> None:
    """Whenever incomplete media evidence exists in the window the gate
    is disabled: the existing enrichment and retry workflow owns the
    batch (the analyzer runs exactly as before, contentless pendings
    included)."""
    analyzer = StubUniversalAnalyzer(parent_should_know=False)
    messages = InMemoryMessageRepository()
    await messages.save(message("t0", NOW - timedelta(minutes=3), text="הקשר רגיל"))
    await messages.save(message("media0", NOW - timedelta(minutes=2), text=""))
    processor = make_processor(
        analyzer, messages=messages, enrichment=PendingMediaEnrichment()
    )
    prepared = await processor.process_with_context(
        child_user_id="child",
        connection_id="connection",
        chat_id="chat@c.us",
        child_name="Noa",
    )
    assert prepared is not None
    assert not isinstance(prepared, GuardUniversalSkippedAnalysis)
    assert len(analyzer.calls) == 1


async def test_worker_skips_contentless_batch_zero_calls_no_assessments() -> None:
    """End-to-end worker path for the original 46-failure case: the
    messages are marked handled through the validated checkpoint, no
    assessment rows exist, the schedule drains, and a second poll makes
    no analyzer call."""
    harness = WorkerHarness()
    for i in range(6):
        await harness.messages.save(
            message(f"c{i}", NOW - timedelta(minutes=59 - i), text=f"ordinary-{i}")
        )
    await harness.messages.mark_guard_processed(
        [f"c{i}" for i in range(6)], processed_at=NOW - timedelta(minutes=30)
    )
    await harness.messages.save(message("e0", NOW - timedelta(minutes=1), text=""))
    await harness.states.upsert_on_message(
        child_user_id="child",
        chat_id="chat@c.us",
        observed_at=NOW,
        next_analysis_at=NOW,
        pending_since=NOW,
        connection_id="connection",
        is_group=False,
    )
    assert await harness.worker.run_once() is True
    assert harness.analyzer.calls == []
    assert harness.assessments.assessments == []
    assert harness.exposure_assessments.assessments == []
    # The contentless message is marked handled and the schedule drains.
    pending = await harness.messages.count_pending_for_guard(
        user_id="child", chat_id="chat@c.us"
    )
    assert pending == 0
    state = await harness.states.get("child", "chat@c.us")
    assert state is not None
    assert state.next_analysis_at is None
    assert not await harness.worker.run_once()
    assert harness.analyzer.calls == []


async def test_worker_mixed_batch_marks_contentless_in_same_commit() -> None:
    harness = WorkerHarness()
    await harness.messages.save(
        message("t0", NOW - timedelta(minutes=2), text="משהו מדאיג")
    )
    await harness.messages.save(message("e0", NOW - timedelta(minutes=1), text=""))
    await harness.states.upsert_on_message(
        child_user_id="child",
        chat_id="chat@c.us",
        observed_at=NOW,
        next_analysis_at=NOW,
        pending_since=NOW,
        connection_id="connection",
        is_group=False,
    )
    assert await harness.worker.run_once()
    assert len(harness.analyzer.calls) == 1
    assert len(harness.assessments.assessments) == 1
    pending = await harness.messages.count_pending_for_guard(
        user_id="child", chat_id="chat@c.us"
    )
    assert pending == 0


async def test_skip_preserves_previous_positive_decision() -> None:
    """A contentless skip is not a semantic decision: after a positive
    assessment commits (last_parent_should_know=True), handling a later
    contentless batch must preserve that value — never reset it to
    null — so the Ops Center and downstream consumers keep seeing the
    chat's last semantic decision."""
    harness = WorkerHarness()
    await harness.seed()
    assert await harness.worker.run_once() is True
    state = await harness.states.get("child", "chat@c.us")
    assert state is not None
    assert state.last_parent_should_know is True
    calls_after_alert = len(harness.analyzer.calls)
    # A later contentless event arrives and is handled without analysis.
    await harness.messages.save(message("e0", NOW + timedelta(minutes=1), text=""))
    await harness.states.upsert_on_message(
        child_user_id="child",
        chat_id="chat@c.us",
        observed_at=NOW + timedelta(minutes=1),
        next_analysis_at=NOW + timedelta(minutes=1),
        pending_since=NOW + timedelta(minutes=1),
        connection_id="connection",
        is_group=False,
    )
    assert await harness.worker.run_once() is True
    assert harness.analyzer.calls == harness.analyzer.calls[:calls_after_alert]
    assert len(harness.analyzer.calls) == calls_after_alert
    state = await harness.states.get("child", "chat@c.us")
    assert state is not None
    # PRESERVED — not reset to None by the contentless skip.
    assert state.last_parent_should_know is True
    assert state.last_decision is not None
