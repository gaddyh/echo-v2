"""Tests for newsletter routing in the Baseline B worker."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from echo_v2.domain.guard_judge_evaluation import GuardJudgeJobPayload
from echo_v2.domain.guard_newsletter import NewsletterAssessment
from echo_v2.domain.guard_simple import (
    SafetyAssessment,
    SimpleConversation,
    SimpleConversationMessage,
)
from echo_v2.persistence.guard_chat_lock import InMemoryGuardChatLock
from echo_v2.persistence.guard_repositories import InMemoryGuardChatStateRepository
from echo_v2.persistence.guard_simple_repositories import (
    InMemoryGuardSimpleAssessmentCommitRepository,
    InMemoryGuardSimpleAssessmentRepository,
)
from echo_v2.services.guard_newsletter_processor import (
    GuardNewsletterPreparedAnalysis,
)
from echo_v2.services.guard_simple_processor import GuardSimplePreparedAnalysis
from echo_v2.services.guard_simple_worker import GuardSimpleAnalysisWorker

pytestmark = pytest.mark.asyncio
NOW = datetime(2026, 12, 13, 12, tzinfo=timezone.utc)
CHANNEL = "channel@newsletter"


class FakeUsers:
    async def get_user_info_by_id(self, user_id: str):
        return "+972501234567", "Shay"


class RecordingIncidentEvaluator:
    def __init__(self) -> None:
        self.security_calls: list[tuple[object, str]] = []
        self.newsletter_calls: list[tuple[NewsletterAssessment, str]] = []

    async def evaluate_security(self, *, assessment, assessment_id: str) -> str:
        self.security_calls.append((assessment, assessment_id))
        return "scheduled"

    async def evaluate_exposure(
        self, *, assessment, assessment_id: str, **kwargs
    ) -> str:
        return "scheduled"

    async def evaluate_newsletter(
        self, *, assessment: NewsletterAssessment, assessment_id: str
    ) -> str:
        self.newsletter_calls.append((assessment, assessment_id))
        return "scheduled"

    async def reconcile_pending(self, *, limit: int) -> int:
        return 0

    async def mark_evaluation_failed(self, *, assessment_id: str, error: str) -> None:
        return None


class FakeSecurityProcessor:
    """Records calls; used to prove the newsletter branch never reaches it."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    async def process_with_context(self, **kwargs):
        self.calls.append(kwargs["chat_id"])
        assessment = SafetyAssessment(
            parent_should_know=False,
            child_role="participant",
            summary="s",
            evidence_message_ids=(),
            reason="r",
            child_user_id=kwargs["child_user_id"],
            connection_id=kwargs["connection_id"],
            chat_id=kwargs["chat_id"],
            created_at=NOW,
        )
        return GuardSimplePreparedAnalysis(
            security_assessment=assessment,
            exposure_assessment=None,
            security_conversation=SimpleConversation(
                child_user_id=kwargs["child_user_id"],
                child_name=kwargs["child_name"],
                chat_id=kwargs["chat_id"],
                chat_type="private",
                connection_id=kwargs["connection_id"],
                timezone="UTC",
                window_start=NOW,
                window_end=NOW,
                monitored_child_role="child",
                pending_message_ids=("m1",),
            ),
            exposure_conversation=None,
        )


class FakeNewsletterProcessor:
    def __init__(self, parent_should_know: bool | None = False) -> None:
        self.parent_should_know = parent_should_know
        self.calls: list[str] = []

    async def process_with_context(self, **kwargs):
        self.calls.append(kwargs["chat_id"])
        assessment = NewsletterAssessment(
            parent_should_know=self.parent_should_know,
            summary="סיכום",
            evidence_message_ids=("m1",) if self.parent_should_know else (),
            reason="reason",
            child_user_id=kwargs["child_user_id"],
            child_name=kwargs["child_name"],
            connection_id=kwargs["connection_id"],
            chat_id=kwargs["chat_id"],
            chat_type="channel",
            created_at=NOW,
        )
        return GuardNewsletterPreparedAnalysis(
            newsletter_assessment=assessment,
            newsletter_conversation=SimpleConversation(
                child_user_id=kwargs["child_user_id"],
                child_name="",
                chat_id=kwargs["chat_id"],
                chat_type="channel",
                connection_id=kwargs["connection_id"],
                timezone="UTC",
                window_start=NOW,
                window_end=NOW,
                monitored_child_role="child",
                messages=(),
                pending_message_ids=("m1",),
            ),
        )


def build_worker(
    *,
    states: InMemoryGuardChatStateRepository,
    security_processor: FakeSecurityProcessor,
    newsletter_processor: FakeNewsletterProcessor | None,
    incident_evaluator: RecordingIncidentEvaluator | None = None,
    assessments: InMemoryGuardSimpleAssessmentRepository | None = None,
) -> tuple[GuardSimpleAnalysisWorker, InMemoryGuardSimpleAssessmentCommitRepository]:
    assessments = assessments or InMemoryGuardSimpleAssessmentRepository()
    commit = InMemoryGuardSimpleAssessmentCommitRepository(states, assessments)
    worker = GuardSimpleAnalysisWorker(
        state_repo=states,
        processor=security_processor,  # type: ignore[arg-type]
        commit_repo=commit,
        users=FakeUsers(),
        incident_evaluator=incident_evaluator,
        newsletter_processor=newsletter_processor,  # type: ignore[arg-type]
    )
    return worker, commit


async def arm(states: InMemoryGuardChatStateRepository, chat_id: str) -> None:
    await states.upsert_on_message(
        child_user_id="child",
        chat_id=chat_id,
        observed_at=NOW,
        next_analysis_at=NOW,
        pending_since=NOW,
        connection_id="connection",
    )


async def test_newsletter_routes_exclusively_to_newsletter_processor() -> None:
    states = InMemoryGuardChatStateRepository()
    await arm(states, CHANNEL)
    await arm(states, "dm@lid")
    security = FakeSecurityProcessor()
    newsletter = FakeNewsletterProcessor()
    worker, commit = build_worker(
        states=states,
        security_processor=security,
        newsletter_processor=newsletter,
    )
    assert await worker.run_once()
    # The channel went ONLY to the newsletter processor; the DM went only
    # to the Security processor. Newsletter replaces Security on channels.
    assert newsletter.calls == [CHANNEL]
    assert security.calls == ["dm@lid"]
    assert [a.chat_id for a in commit.newsletter_assessments] == [CHANNEL]
    assert len(commit._assessments.assessments) == 1
    assert commit._assessments.assessments[0].chat_id == "dm@lid"


async def test_flag_off_keeps_security_on_channels_unchanged() -> None:
    states = InMemoryGuardChatStateRepository()
    await arm(states, CHANNEL)
    security = FakeSecurityProcessor()
    worker, commit = build_worker(
        states=states,
        security_processor=security,
        newsletter_processor=None,
    )
    assert await worker.run_once()
    assert security.calls == [CHANNEL]
    assert not commit.newsletter_assessments
    # Security assessment persisted with the historical "private" label.
    assert commit._assessments.assessments[0].chat_type == "private"


async def test_newsletter_assessment_persisted_with_channel_type() -> None:
    states = InMemoryGuardChatStateRepository()
    await arm(states, CHANNEL)
    worker, commit = build_worker(
        states=states,
        security_processor=FakeSecurityProcessor(),
        newsletter_processor=FakeNewsletterProcessor(parent_should_know=False),
    )
    assert await worker.run_once()
    (assessment,) = commit.newsletter_assessments
    assert assessment.chat_type == "channel"
    assert assessment.parent_should_know is False


async def test_newsletter_incident_evaluated_only_on_commit() -> None:
    states = InMemoryGuardChatStateRepository()
    await arm(states, CHANNEL)
    incidents = RecordingIncidentEvaluator()
    worker, _commit = build_worker(
        states=states,
        security_processor=FakeSecurityProcessor(),
        newsletter_processor=FakeNewsletterProcessor(parent_should_know=True),
        incident_evaluator=incidents,
    )
    assert await worker.run_once()
    assert len(incidents.newsletter_calls) == 1
    assessment, assessment_id = incidents.newsletter_calls[0]
    assert assessment.parent_should_know is True
    assert assessment_id
    assert not incidents.security_calls


class _FakeJudge:
    model = "gpt-6-luna"
    provider = "openai"

    @property
    def prompt_version(self) -> str:
        return "guard-newsletter-judge-v1"


class RecordingJudgeEvaluations:
    def __init__(self) -> None:
        self.enqueued: list[tuple[str, str, GuardJudgeJobPayload]] = []

    async def enqueue(
        self, *, child_user_id: str, assessment_id: str, payload: GuardJudgeJobPayload
    ) -> None:
        self.enqueued.append((child_user_id, assessment_id, payload))

    async def claim_due(self, *, limit: int, now=None, lease_seconds=None):
        return []

    async def count_pending(self) -> int:
        return 0


def _newsletter_judge_job(
    assessment: NewsletterAssessment, worker: GuardSimpleAnalysisWorker
):
    return worker._make_judge_job(
        guard_type="newsletter",
        judge=_FakeJudge(),  # type: ignore[arg-type]
        sample_rate=1.0,
        assessment=assessment,
        conversation=SimpleConversation(
            child_user_id="child",
            child_name="",
            chat_id=CHANNEL,
            chat_type="channel",
            connection_id="connection",
            timezone="UTC",
            window_start=NOW,
            window_end=NOW,
            monitored_child_role="child",
            messages=(SimpleConversationMessage("m1", "other", "channel post"),),
        ),
        sample_key="child:channel@newsletter:1",
    )


async def test_operational_nulls_are_never_enrolled_for_judgment() -> None:
    states = InMemoryGuardChatStateRepository()
    assessments = InMemoryGuardSimpleAssessmentRepository()
    commit = InMemoryGuardSimpleAssessmentCommitRepository(states, assessments)
    worker = GuardSimpleAnalysisWorker(
        state_repo=states,
        processor=FakeSecurityProcessor(),  # type: ignore[arg-type]
        commit_repo=commit,
        users=FakeUsers(),
        judge_evaluations=RecordingJudgeEvaluations(),  # type: ignore[arg-type]
        newsletter_processor=FakeNewsletterProcessor(),  # type: ignore[arg-type]
    )
    # Backend-boundary operational nulls: never judged (amendment 3).
    for reason in ("incomplete_media_evidence", "empty_context"):
        assessment = NewsletterAssessment(
            parent_should_know=None,
            summary="deferred",
            evidence_message_ids=(),
            reason=reason,
            model="gpt-6-luna",
            prompt_version="newsletter-v1",
            analyzer_version="2026-12-13.2",
            diagnostics={"llm_skipped": True} if reason == "empty_context" else {},
        )
        assert _newsletter_judge_job(assessment, worker) is None
    # llm_skipped model=none path.
    assessment = NewsletterAssessment(
        parent_should_know=False,
        summary="s",
        evidence_message_ids=(),
        reason="r",
        model="none",
        prompt_version="none",
        analyzer_version="none",
    )
    assert _newsletter_judge_job(assessment, worker) is None


async def test_valid_binary_assessment_enrolls_for_judgment() -> None:
    states = InMemoryGuardChatStateRepository()
    assessments = InMemoryGuardSimpleAssessmentRepository()
    commit = InMemoryGuardSimpleAssessmentCommitRepository(states, assessments)
    worker = GuardSimpleAnalysisWorker(
        state_repo=states,
        processor=FakeSecurityProcessor(),  # type: ignore[arg-type]
        commit_repo=commit,
        users=FakeUsers(),
        judge_evaluations=RecordingJudgeEvaluations(),  # type: ignore[arg-type]
        newsletter_processor=FakeNewsletterProcessor(),  # type: ignore[arg-type]
    )
    assessment = NewsletterAssessment(
        parent_should_know=True,
        summary="s",
        evidence_message_ids=("m1",),
        reason="r",
        model="gpt-6-luna",
        prompt_version="newsletter-v1",
        analyzer_version="2026-12-13.2",
    )
    job = _newsletter_judge_job(assessment, worker)
    assert job is not None
    assert job.guard_type == "newsletter"
    assert job.analyzer_output["parent_should_know"] is True
    assert "child_role" not in job.analyzer_output
    assert job.analyzer_policy  # the production newsletter system prompt


async def test_drain_when_no_pending_on_newsletter_path() -> None:
    states = InMemoryGuardChatStateRepository()
    await arm(states, CHANNEL)

    # No pending messages: the newsletter processor returns None and the
    # schedule must drain (rollback safety: no stranded schedules).
    class DrainingNewsletterProcessor:
        async def process_with_context(self, **kwargs):
            return None

    worker3, _ = build_worker(
        states=states,
        security_processor=FakeSecurityProcessor(),
        newsletter_processor=DrainingNewsletterProcessor(),  # type: ignore[arg-type]
    )
    assert await worker3.run_once()
    state = await states.get("child", CHANNEL)
    assert state is not None
    assert state.next_analysis_at is None


# --- Newsletter V2 routing (per-post analyzer behind its own flag) ------------


class FakeNewsletterV2Processor:
    """Returns a prepared V2 analysis; records calls."""

    def __init__(
        self,
        *,
        assessment: NewsletterAssessment | None,
        posts: list | None = None,
        completed: tuple = (),
        awaiting: tuple = (),
        next_retry_at=None,
        fail: Exception | None = None,
    ) -> None:
        self.assessment = assessment
        self.posts = posts or []
        self.completed = completed
        self.awaiting = awaiting
        self.next_retry_at = next_retry_at
        self.fail = fail
        self.calls: list[str] = []

    async def process_with_context(self, **kwargs):
        from echo_v2.services.guard_newsletter_v2 import NewsletterV2PreparedAnalysis

        self.calls.append(kwargs["chat_id"])
        if self.fail is not None:
            raise self.fail
        return NewsletterV2PreparedAnalysis(
            assessment=self.assessment,
            posts=tuple(self.posts),
            conversation=SimpleConversation(
                child_user_id=kwargs["child_user_id"],
                child_name="",
                chat_id=kwargs["chat_id"],
                chat_type="channel",
                connection_id=kwargs["connection_id"],
                timezone="UTC",
                window_start=NOW,
                window_end=NOW,
                monitored_child_role="child",
                messages=(SimpleConversationMessage("m1", "Channel", "channel post"),),
                pending_message_ids=tuple(self.completed + self.awaiting),
            ),
            completed_message_ids=self.completed,
            awaiting_message_ids=self.awaiting,
            next_retry_at=self.next_retry_at,
            diagnostics={
                "analyzer": "newsletter_v2",
                "post_state_counts": {"fully_assessed": len(self.completed)},
                "links_total": 0,
                "links_fetched": 0,
                "links_cache_hits": 0,
                "model_calls": 1 if self.assessment else 0,
                "call_latencies_ms": [1500] if self.assessment else [],
            },
        )


def build_v2_worker(
    *,
    states: InMemoryGuardChatStateRepository,
    security_processor: FakeSecurityProcessor,
    newsletter_processor: FakeNewsletterProcessor | None,
    newsletter_v2_processor: FakeNewsletterV2Processor | None,
    incident_evaluator: RecordingIncidentEvaluator | None = None,
    judge_evaluations=None,
    newsletter_judge=None,
) -> tuple[GuardSimpleAnalysisWorker, InMemoryGuardSimpleAssessmentCommitRepository]:
    assessments = InMemoryGuardSimpleAssessmentRepository()
    commit = InMemoryGuardSimpleAssessmentCommitRepository(
        states, assessments, judge_evaluations=judge_evaluations
    )
    worker = GuardSimpleAnalysisWorker(
        state_repo=states,
        processor=security_processor,  # type: ignore[arg-type]
        commit_repo=commit,
        users=FakeUsers(),
        incident_evaluator=incident_evaluator,
        judge_evaluations=judge_evaluations,
        newsletter_judge=newsletter_judge,
        newsletter_processor=newsletter_processor,  # type: ignore[arg-type]
        newsletter_v2_processor=newsletter_v2_processor,  # type: ignore[arg-type]
    )
    return worker, commit


async def test_v2_replaces_v1_and_security_on_channels() -> None:
    """V2 takes precedence: the channel goes exclusively to the V2
    processor; v1 and Security never run alongside it."""
    states = InMemoryGuardChatStateRepository()
    await arm(states, CHANNEL)
    await arm(states, "dm@lid")
    security = FakeSecurityProcessor()
    v1 = FakeNewsletterProcessor()
    v2 = FakeNewsletterV2Processor(
        assessment=NewsletterAssessment(
            parent_should_know=False,
            summary="s",
            evidence_message_ids=(),
            reason="r",
            child_user_id="child",
            connection_id="connection",
            chat_id=CHANNEL,
            chat_type="channel",
            created_at=NOW,
        ),
        completed=("m1",),
    )
    worker, commit = build_v2_worker(
        states=states,
        security_processor=security,
        newsletter_processor=v1,
        newsletter_v2_processor=v2,
    )
    assert await worker.run_once()
    assert v2.calls == [CHANNEL]
    assert v1.calls == []  # V2 replaces the v1 arm
    assert security.calls == ["dm@lid"]  # non-channel chats unaffected
    assert [a.chat_id for a in commit.newsletter_assessments] == [CHANNEL]


async def test_v2_flag_off_routes_channels_to_v1_exactly_as_before() -> None:
    states = InMemoryGuardChatStateRepository()
    await arm(states, CHANNEL)
    security = FakeSecurityProcessor()
    v1 = FakeNewsletterProcessor()
    worker, commit = build_v2_worker(
        states=states,
        security_processor=security,
        newsletter_processor=v1,
        newsletter_v2_processor=None,
    )
    assert await worker.run_once()
    assert v1.calls == [CHANNEL]
    assert security.calls == []
    assert [a.chat_id for a in commit.newsletter_assessments] == [CHANNEL]


async def test_v2_committed_positive_window_alerts_through_incident_tracker() -> None:
    states = InMemoryGuardChatStateRepository()
    await arm(states, CHANNEL)
    evaluator = RecordingIncidentEvaluator()
    judge_evaluations = RecordingJudgeEvaluations()
    from echo_v2.domain.newsletter_v2 import (
        NewsletterPostAssessment,
        NewsletterPostState,
    )

    post = NewsletterPostAssessment(
        child_user_id="child",
        chat_id=CHANNEL,
        connection_id="connection",
        message_id="m1",
        post_state=NewsletterPostState.FULLY_ASSESSED,
        parent_should_know=True,
        harm_categories=("scam",),
        severity="high",
        evidence_message_ids=("m1",),
    )
    v2 = FakeNewsletterV2Processor(
        assessment=NewsletterAssessment(
            parent_should_know=True,
            summary="הערוץ פרסם פוסט אחד שתוכנו מדאיג (הונאה). מומלץ להעביר לבדיקה.",
            evidence_message_ids=("m1",),
            reason="post m1: scam",
            child_user_id="child",
            connection_id="connection",
            chat_id=CHANNEL,
            chat_type="channel",
            created_at=NOW,
            first_detected_at=NOW,
        ),
        posts=[post],
        completed=("m1",),
    )
    worker, commit = build_v2_worker(
        states=states,
        security_processor=FakeSecurityProcessor(),
        newsletter_processor=None,
        newsletter_v2_processor=v2,
        incident_evaluator=evaluator,
        judge_evaluations=judge_evaluations,
        newsletter_judge=_FakeJudge(),
    )
    assert await worker.run_once()
    # At most one notification per window: exactly one incident evaluation.
    assert len(evaluator.newsletter_calls) == 1
    assessment, _assessment_id = evaluator.newsletter_calls[0]
    assert assessment.parent_should_know is True
    # The judge outbox enrolled the binary window assessment.
    assert len(judge_evaluations.enqueued) == 1
    assert judge_evaluations.enqueued[0][2].guard_type == "newsletter"
    # The completed post's message was marked processed.
    assert commit.newsletter_v2_posts[0].message_id == "m1"
    assert (
        commit.newsletter_v2_posts[0].post_state is NewsletterPostState.FULLY_ASSESSED
    )


async def test_v2_awaiting_window_defers_with_retry_and_never_alerts() -> None:
    """A window containing only pending posts generates no alert; the
    chat reschedules to the bounded evidence retry."""
    states = InMemoryGuardChatStateRepository()
    await arm(states, CHANNEL)
    evaluator = RecordingIncidentEvaluator()
    from echo_v2.domain.newsletter_v2 import (
        NewsletterPostAssessment,
        NewsletterPostState,
    )

    post = NewsletterPostAssessment(
        child_user_id="child",
        chat_id=CHANNEL,
        connection_id="connection",
        message_id="m1",
        post_state=NewsletterPostState.AWAITING_EVIDENCE,
        evidence_status="pending",
        retry_recommended=True,
        next_retry_at=NOW + timedelta(minutes=20),
    )
    v2 = FakeNewsletterV2Processor(
        assessment=None,
        posts=[post],
        awaiting=("m1",),
        next_retry_at=NOW + timedelta(minutes=20),
    )
    worker, commit = build_v2_worker(
        states=states,
        security_processor=FakeSecurityProcessor(),
        newsletter_processor=None,
        newsletter_v2_processor=v2,
        incident_evaluator=evaluator,
    )
    assert await worker.run_once()
    assert evaluator.newsletter_calls == []  # no alert from pending windows
    assert not commit.newsletter_assessments  # no fabricated window verdict
    state = await states.get("child", CHANNEL)
    assert state.next_analysis_at == NOW + timedelta(minutes=20)
    assert state.next_analysis_reason == "awaiting_evidence_retry"
    # The awaiting post's message stays Guard-unprocessed.
    assert commit.newsletter_v2_posts[0].post_state is (
        NewsletterPostState.AWAITING_EVIDENCE
    )


async def test_v2_analyzer_failure_backs_off_without_alert() -> None:
    from guardmyteen_ai.providers.openai import ProviderError

    states = InMemoryGuardChatStateRepository()
    await arm(states, CHANNEL)
    evaluator = RecordingIncidentEvaluator()
    v2 = FakeNewsletterV2Processor(
        assessment=None,
        fail=ProviderError("Contract violation: bad output"),
    )
    worker, _commit = build_v2_worker(
        states=states,
        security_processor=FakeSecurityProcessor(),
        newsletter_processor=None,
        newsletter_v2_processor=v2,
        incident_evaluator=evaluator,
    )
    assert await worker.run_once()
    assert evaluator.newsletter_calls == []
    state = await states.get("child", CHANNEL)
    assert state.next_analysis_reason == "analysis_failure_backoff"


async def test_private_group_and_newsletter_v2_share_concurrent_poll():
    states = InMemoryGuardChatStateRepository()
    await arm(states, CHANNEL)
    await arm(states, "dm@lid")
    await states.upsert_on_message(
        child_user_id="child",
        chat_id="group@g.us",
        observed_at=NOW,
        next_analysis_at=NOW,
        pending_since=NOW,
        connection_id="connection",
        is_group=True,
    )
    entered = set()
    all_entered = asyncio.Event()

    async def rendezvous(chat_id):
        entered.add(chat_id)
        if len(entered) == 3:
            all_entered.set()
        await asyncio.wait_for(all_entered.wait(), timeout=3)

    class ConcurrentSecurity(FakeSecurityProcessor):
        async def process_with_context(self, **kwargs):
            await rendezvous(kwargs["chat_id"])
            return await super().process_with_context(**kwargs)

    class ConcurrentNewsletter(FakeNewsletterV2Processor):
        async def process_with_context(self, **kwargs):
            await rendezvous(kwargs["chat_id"])
            return await super().process_with_context(**kwargs)

    security = ConcurrentSecurity()
    v1 = FakeNewsletterProcessor()
    v2 = ConcurrentNewsletter(
        assessment=NewsletterAssessment(
            parent_should_know=False,
            summary="s",
            evidence_message_ids=(),
            reason="r",
            child_user_id="child",
            connection_id="connection",
            chat_id=CHANNEL,
            chat_type="channel",
            created_at=NOW,
        ),
        completed=("m1",),
    )
    assessments = InMemoryGuardSimpleAssessmentRepository()
    commit = InMemoryGuardSimpleAssessmentCommitRepository(states, assessments)
    worker = GuardSimpleAnalysisWorker(
        state_repo=states,
        processor=security,
        commit_repo=commit,
        users=FakeUsers(),
        newsletter_processor=v1,
        newsletter_v2_processor=v2,
        chat_lock=InMemoryGuardChatLock(),
        analysis_concurrency=3,
    )
    assert await worker.run_once()
    assert sorted(security.calls) == ["dm@lid", "group@g.us"]
    assert v1.calls == []
    assert v2.calls == [CHANNEL]
    assert len(assessments.assessments) == 2
    assert [a.chat_id for a in commit.newsletter_assessments] == [CHANNEL]
    for chat_id in entered:
        state = await states.get("child", chat_id)
        assert state.last_analyzed_version == state.activity_version
