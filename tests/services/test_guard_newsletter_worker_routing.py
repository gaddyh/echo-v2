"""Tests for newsletter routing in the Baseline B worker."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from echo_v2.domain.guard_judge_evaluation import GuardJudgeJobPayload
from echo_v2.domain.guard_newsletter import NewsletterAssessment
from echo_v2.domain.guard_simple import (
    SafetyAssessment,
    SimpleConversation,
    SimpleConversationMessage,
)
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
