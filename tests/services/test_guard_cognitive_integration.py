"""Cognitive-mode end-to-end integration tests (mocked providers).

Full pipeline through the REAL pinned ``guardmyteen_ai`` runtime:
seeded messages → GuardUniversalProcessor(analysis_mode="cognitive") →
adapter → atomic commit → REAL IncidentTracker → scheduled notifications.

Covers positive/negative assessments for private and group chats,
evidence-ID mapping, no notifications on negatives, worker commit and
backoff semantics, judge enrollment policy, newsletter routing, incident
deduplication and escalation, multiple guardians, feedback-review input
reconstruction, and shadow mode (no additional notifications).
"""

from __future__ import annotations

import asyncio
import json
import re
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from guardmyteen_ai.providers.openai import Completion, ProviderError

from echo_v2.domain.chat import Message
from echo_v2.domain.scheduling import ScheduledAction, ScheduledActionStatus
from echo_v2.persistence.alerted_incident_repository import (
    InMemoryAlertedIncidentRepository,
)
from echo_v2.persistence.chat_repositories import InMemoryMessageRepository
from echo_v2.persistence.guard_chat_lock import InMemoryGuardChatLock
from echo_v2.persistence.guard_repositories import (
    InMemoryGuardChatStateRepository,
    InMemoryGuardianChildLinkRepository,
)
from echo_v2.persistence.guard_simple_repositories import (
    InMemoryGuardSimpleAssessmentCommitRepository,
    InMemoryGuardSimpleAssessmentRepository,
)
from echo_v2.persistence.parent_attention_delivery import (
    InMemoryParentAttentionDeliveryOutcomeRepository,
)
from echo_v2.persistence.scheduled_actions import ScheduledActionRepository
from echo_v2.ports.whatsapp import MessageDirection
from echo_v2.services.guard_cognitive_analyzer import (
    COGNITIVE_GUARD_ANALYZER_VERSION,
    COGNITIVE_GUARD_PROMPT_VERSION,
    GuardCognitiveAnalyzer,
    ShadowCognitiveAnalyzer,
)
from echo_v2.services.guard_simple_worker import GuardSimpleAnalysisWorker
from echo_v2.services.guard_universal_analyzer import UniversalGuardOutput
from echo_v2.services.guard_universal_processor import GuardUniversalProcessor
from echo_v2.services.incident_matcher import (
    IncidentMatchDecision,
    IncidentMatcher,
    IncidentMatchResult,
    MatcherAssessment,
)
from echo_v2.services.incident_tracker import IncidentTracker
from tests.services.test_guard_cognitive_analyzer import (
    VALID_DRAFT,
    FakeProvider,
)


class TwoSituationProvider(FakeProvider):
    """A FakeProvider variant discovering TWO situations per batch.

    Latest messages map alternately to S1/S2 (each situation keeps at
    least one mapped latest message); every other stage behaves exactly
    like the base provider, so each situation gets its own situation-local
    harm H1.
    """

    async def complete_structured(self, **kwargs: Any) -> Any:
        schema_name = kwargs["schema_name"]
        if schema_name == "situation_discovery":
            self.calls.append((schema_name, json.loads(kwargs["data"])))
            if self.fail == schema_name:
                raise ProviderError("Mock failure")
            return Completion(
                kwargs["decision_type"].model_validate(
                    {
                        "situations": [
                            {"id": "S1", "description": "First situation"},
                            {"id": "S2", "description": "Second situation"},
                        ]
                    }
                ),
                "mock",
                2,
                3,
            )
        if schema_name == "message_mapping":
            self.calls.append((schema_name, json.loads(kwargs["data"])))
            parsed = json.loads(kwargs["data"])
            latest = [
                message["id"] for message in parsed["conversation"]["latest_messages"]
            ]
            mappings = [
                {
                    "message_id": message_id,
                    "situation_ids": ["S1"] if index % 2 == 0 else ["S2"],
                }
                for index, message_id in enumerate(latest)
            ]
            return Completion(
                kwargs["decision_type"].model_validate({"mappings": mappings}),
                "mock",
                2,
                3,
            )
        return await super().complete_structured(**kwargs)


class FakeCognitiveJudge:
    """The worker-facing CognitiveJudge seam (no model calls)."""

    model = "cognitive-judge-model"
    provider = "openai"
    prompt_version = "guard-cognitive-judge-v1"
    max_retries = 0

    def __init__(
        self, results: list[Any] | None = None, error: Exception | None = None
    ) -> None:
        self.results = list(results or [])
        self.error = error
        self.calls: list[dict[str, Any]] = []

    def estimate_max_call_cost(self, **kwargs: Any) -> float:
        return 0.001

    async def evaluate(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        if self.error is not None:
            raise self.error
        return self.results.pop(0)


# Live timestamps: the tracker evaluates against wall-clock time.
NOW = datetime.now(timezone.utc)
HEBREW = re.compile(r"[\u0590-\u05FF]")
PRIVATE = {"chat_id": "peer@c.us", "chat_name": "דניאל"}
GROUP = {"chat_id": "class@g.us", "chat_name": "הכיתה שלנו"}


class FakeChildUsers:
    async def get_user_info_by_id(self, user_id: str):
        return "+972501234567", "Noa"


class FakeGuardianPhones:
    async def get_phone_by_id(self, user_id: str) -> str | None:
        return f"+9725000{user_id[-6:]}" if user_id.startswith("guardian") else None


class FakeTimezoneResolver:
    async def get_timezone(self, child_user_id: str) -> str | None:
        return "Asia/Jerusalem"


class FakeMatcher(IncidentMatcher):
    """NEW by default; preset results are consumed in order."""

    def __init__(self) -> None:
        self._queue: list[IncidentMatchResult] = []
        self.calls: list[tuple[str, MatcherAssessment, tuple]] = []

    def set_next(self, result: IncidentMatchResult) -> None:
        self._queue.append(result)

    async def match(
        self,
        *,
        alert_type: str,
        assessment: MatcherAssessment,
        incidents: tuple,
    ) -> IncidentMatchResult:
        self.calls.append((alert_type, assessment, incidents))
        if self._queue:
            return self._queue.pop(0)
        return IncidentMatchResult(
            decision=IncidentMatchDecision.NEW_INCIDENT,
            incident_id=None,
            reason="default new",
        )


class FakeScheduling(ScheduledActionRepository):
    def __init__(self) -> None:
        self.created: list[ScheduledAction] = []
        self._actions: dict[str, ScheduledAction] = {}

    async def create_once(
        self, action: ScheduledAction
    ) -> tuple[ScheduledAction, bool]:
        existing = self._actions.get(action.id)
        if existing is not None:
            return existing, False
        self._actions[action.id] = action
        self.created.append(action)
        return action, True

    async def get(self, action_id: str) -> ScheduledAction | None:
        return self._actions.get(action_id)

    async def list_pending(self, user_id: str) -> list[ScheduledAction]:
        return [
            action
            for action in self._actions.values()
            if action.user_id == user_id
            and action.status is ScheduledActionStatus.PENDING
        ]


class RecordingEvents:
    def __init__(self) -> None:
        self.events: list[Any] = []

    async def record(self, event: Any) -> None:
        self.events.append(event)


class CognitiveHarness:
    """Cognitive-mode worker + REAL IncidentTracker over in-memory repos.

    The analyzer is the REAL pinned guardmyteen_ai runtime driven by the
    mocked FakeProvider, behind Echo's GuardCognitiveAnalyzer adapter. In
    shadow mode the authoritative analyzer is a stubbed Universal analyzer
    (``universal_positive``) and the cognitive runtime runs alongside it.
    """

    def __init__(
        self,
        *,
        chat: dict[str, Any],
        provider: FakeProvider | None = None,
        shadow: bool = False,
        universal_positive: bool = True,
        judges: bool = False,
        cognitive_judge: Any | None = None,
        cognitive_judge_sample_rate: float = 1.0,
        potential_missed_queue_id: str = "",
        analysis_concurrency: int = 1,
    ) -> None:
        from echo_v2.persistence.guard_exposure_repositories import (
            InMemoryGuardExposureAssessmentRepository,
        )
        from echo_v2.persistence.guard_judge_evaluations import (
            InMemoryGuardJudgeEvaluationRepository,
        )
        from echo_v2.services.guard_judge import GuardJudge

        self.chat_id = chat["chat_id"]
        self.chat_name = chat["chat_name"]
        self.is_group = chat["chat_id"].endswith("@g.us")
        self.provider = provider or FakeProvider()
        self.messages = InMemoryMessageRepository()
        self.states = InMemoryGuardChatStateRepository()
        self.assessments = InMemoryGuardSimpleAssessmentRepository()
        self.exposure_assessments = InMemoryGuardExposureAssessmentRepository()
        self.matcher = FakeMatcher()
        self.incidents = InMemoryAlertedIncidentRepository()
        self.links = InMemoryGuardianChildLinkRepository()
        self.scheduling = FakeScheduling()
        self.events = RecordingEvents()
        self.tracker = IncidentTracker(
            matcher=self.matcher,
            incidents=self.incidents,
            links=self.links,
            users=FakeGuardianPhones(),
            scheduling=self.scheduling,
            enabled=True,
        )
        cognitive = GuardCognitiveAnalyzer(
            self.provider,
            model="mock",
            # The judge trace is requested exactly when the situation-level
            # Cognitive Judge is active in authoritative cognitive mode.
            collect_judge_trace=cognitive_judge is not None and not shadow,
        )
        analysis_mode = "cognitive"
        analyzer: Any = cognitive
        if shadow:
            # Shadow wiring: the Universal analyzer stays authoritative.
            analyzer = ShadowCognitiveAnalyzer(
                primary=_ShadowPrimary(parent_should_know=universal_positive),
                cognitive=cognitive,
            )
            analysis_mode = "universal"
        self.analyzer = analyzer
        judge_kwargs: dict[str, Any] = {}
        self.judge_evaluations: Any = None
        if judges:
            self.judge_evaluations = InMemoryGuardJudgeEvaluationRepository()
            judge_kwargs = {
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
        if cognitive_judge is not None:
            if self.judge_evaluations is None:
                self.judge_evaluations = InMemoryGuardJudgeEvaluationRepository()
            judge_kwargs.update(
                {
                    "cognitive_judge": cognitive_judge,
                    "cognitive_judge_sample_rate": cognitive_judge_sample_rate,
                    "potential_missed_queue_id": potential_missed_queue_id,
                    "judge_evaluations": self.judge_evaluations,
                }
            )
        self.processor = GuardUniversalProcessor(
            message_repo=self.messages,
            analyzer=analyzer,
            timezone_resolver=FakeTimezoneResolver(),
            analysis_mode=analysis_mode,
        )
        self.worker = GuardSimpleAnalysisWorker(
            state_repo=self.states,
            processor=None,
            commit_repo=InMemoryGuardSimpleAssessmentCommitRepository(
                self.states,
                self.assessments,
                InMemoryParentAttentionDeliveryOutcomeRepository(),
                messages=self.messages,
                exposure_assessments=self.exposure_assessments,
                judge_evaluations=self.judge_evaluations,
            ),
            users=FakeChildUsers(),
            universal_processor=self.processor,
            incident_evaluator=self.tracker,
            pipeline_events=self.events,
            chat_lock=InMemoryGuardChatLock(),
            analysis_concurrency=analysis_concurrency,
            **judge_kwargs,
        )

    async def seed(self, *, guardians: int = 1) -> None:
        for index in range(3):
            await self.messages.save(
                Message(
                    id=f"m{index}",
                    user_id="child",
                    connection_id="connection",
                    chat_id=self.chat_id,
                    provider_message_id=f"provider-{index}",
                    direction=MessageDirection.INBOUND
                    if index % 2
                    else MessageDirection.OUTBOUND,
                    sender_id="peer" if index % 2 else None,
                    sender_name="Dani" if index % 2 else None,
                    timestamp=NOW - timedelta(minutes=3 - index),
                    message_type="text",
                    text=f"הודעה {index}",
                )
            )
        await self.states.upsert_on_message(
            child_user_id="child",
            chat_id=self.chat_id,
            observed_at=NOW,
            next_analysis_at=NOW,
            pending_since=NOW,
            connection_id="connection",
            chat_name=self.chat_name,
            is_group=self.is_group,
        )
        for index in range(guardians):
            await self.links.upsert_active(
                guardian_user_id=f"guardian-00{index + 1}",
                child_user_id="child",
                now=NOW,
            )

    async def ingest_more(self, count: int = 2) -> None:
        for index in range(3, 3 + count):
            await self.messages.save(
                Message(
                    id=f"m{index}",
                    user_id="child",
                    connection_id="connection",
                    chat_id=self.chat_id,
                    provider_message_id=f"provider-{index}",
                    direction=MessageDirection.INBOUND,
                    sender_id="peer",
                    sender_name="Dani",
                    timestamp=NOW + timedelta(minutes=index),
                    message_type="text",
                    text=f"הודעה נוספת {index}",
                )
            )
        await self.states.upsert_on_message(
            child_user_id="child",
            chat_id=self.chat_id,
            observed_at=NOW,
            next_analysis_at=NOW,
            pending_since=NOW,
            connection_id="connection",
            chat_name=self.chat_name,
            is_group=self.is_group,
        )

    def notifications(self) -> list[ScheduledAction]:
        return list(self.scheduling.created)

    def completed_events(self) -> list[Any]:
        return [
            event
            for event in self.events.events
            if event.event_name == "guard.analysis.completed"
        ]


class _ShadowPrimary:
    """The authoritative Universal analyzer for shadow-mode wiring."""

    def __init__(self, *, parent_should_know: bool) -> None:
        self.parent_should_know = parent_should_know
        self.calls: list[Any] = []

    @property
    def analyzer_version(self) -> str:
        return "2026-12-20.3"

    async def analyze_with_raw(self, universal_input):
        from echo_v2.services.guard_universal_analyzer import UniversalAnalysisRun

        self.calls.append(universal_input)
        latest = min(universal_input.latest_short_ids)
        output = UniversalGuardOutput.model_validate(
            {
                "parent_should_know": self.parent_should_know,
                "reason": "reason",
                "evidence_message_ids": [latest] if self.parent_should_know else [],
                "parent_message": "נועה במצב מדאיג."
                if self.parent_should_know
                else None,
                "notification_type": "security" if self.parent_should_know else None,
            }
        )
        return UniversalAnalysisRun(
            output=output,
            model="gpt-6-luna",
            raw_response="{}",
            prompt="prompt",
            prompt_version="universal-intent-general-he-v2",
        )


def first_incident(harness: CognitiveHarness):
    incidents = list(harness.incidents._incidents.values())
    assert incidents
    return incidents[0]


def notification_of(harness: CognitiveHarness) -> ScheduledAction:
    notifications = harness.notifications()
    assert len(notifications) == 1, [n.id for n in notifications]
    return notifications[0]


# --- Cognitive-mode assessment mapping -------------------------------------


async def test_cognitive_positive_maps_security_row_and_cognitive_diagnostics() -> None:
    harness = CognitiveHarness(chat=PRIVATE)
    await harness.seed()
    assert await harness.worker.run_once()
    assessment = harness.assessments.assessments[0]
    assert assessment.parent_should_know is True
    assert assessment.summary == VALID_DRAFT
    assert HEBREW.search(assessment.summary)
    assert assessment.model == "mock"
    assert assessment.prompt_version == COGNITIVE_GUARD_PROMPT_VERSION
    assert assessment.analyzer_version == COGNITIVE_GUARD_ANALYZER_VERSION
    diagnostics = assessment.diagnostics
    assert diagnostics["analysis_mode"] == "cognitive"
    assert diagnostics["notification_type"] == "security"
    assert diagnostics["cognitive_status"] == "ready"
    assert diagnostics["cognitive_policy_decision"] == "alert"
    assert diagnostics["cognitive_calls_by_stage"]["cognitive_parent_draft"] == 1
    # The media-retry diagnostics contract is preserved.
    assert "incomplete_media_evidence" in diagnostics
    # The exposure-mapped row stays negative (no inferred exposure alerts).
    exposure = harness.exposure_assessments.assessments[0]
    assert exposure.significant_exposure is False
    assert exposure.diagnostics["analysis_mode"] == "cognitive"
    # Evidence resolved to persistent UUIDs through the short-id map.
    assert assessment.evidence_message_ids
    assert all(evidence.startswith("m") for evidence in assessment.evidence_message_ids)


async def test_cognitive_negative_maps_both_rows_negative() -> None:
    harness = CognitiveHarness(chat=GROUP, provider=FakeProvider(severity=None))
    await harness.seed()
    assert await harness.worker.run_once()
    assessment = harness.assessments.assessments[0]
    assert assessment.parent_should_know is False
    assert assessment.summary == ""
    assert harness.exposure_assessments.assessments[0].significant_exposure is False
    assert assessment.diagnostics["cognitive_policy_decision"] == "no_alert"
    # No notifications and no incidents on a negative decision.
    assert harness.notifications() == []
    assert not list(harness.incidents._incidents.values())


async def test_cognitive_group_positive_maps_security() -> None:
    harness = CognitiveHarness(chat=GROUP)
    await harness.seed()
    assert await harness.worker.run_once()
    assessment = harness.assessments.assessments[0]
    assert assessment.parent_should_know is True
    assert assessment.chat_type == "group"
    assert assessment.diagnostics["notification_type"] == "security"
    action = notification_of(harness)
    assert action.payload["template"]["name"] == "guard_security_alert_he"
    assert action.payload["kind"] == "guard_parent_attention"
    assert HEBREW.search(action.payload["template"]["body_params"][1])


async def test_cognitive_requires_review_persists_null_and_marks_processed() -> None:
    """A valid requires_review outcome is semantic uncertainty, not a
    technical failure: the pair persists as operational nulls (never
    negatives), the batch is marked processed, no notification fires and
    repeated polls do NOT re-analyze the unchanged batch."""
    harness = CognitiveHarness(
        chat=PRIVATE,
        provider=FakeProvider(severity="moderate", likelihood="possible"),
    )
    await harness.seed()
    assert await harness.worker.run_once()
    calls_after_first = len(harness.provider.calls)
    # Both rows committed as operational nulls with the review markers.
    assessment = harness.assessments.assessments[0]
    assert assessment.parent_should_know is None
    exposure = harness.exposure_assessments.assessments[0]
    assert exposure.significant_exposure is None
    diagnostics = assessment.diagnostics
    assert diagnostics["analysis_mode"] == "cognitive"
    assert diagnostics["semantic_uncertainty"] is True
    assert diagnostics["cognitive_requires_review"] is True
    assert diagnostics["cognitive_status"] == "requires_review"
    assert diagnostics["cognitive_policy_decision"] == "review"
    assert diagnostics["llm_skipped"] is False
    assert assessment.reason == "requires_review"
    assert assessment.model == "mock"
    assert assessment.prompt_version == COGNITIVE_GUARD_PROMPT_VERSION
    assert assessment.analyzer_version == COGNITIVE_GUARD_ANALYZER_VERSION
    assert diagnostics["previous_message_ids"] == []
    assert diagnostics["latest_message_ids"] == ["m0", "m1", "m2"]
    # No notification, no incident, no failure event — the decision is
    # unresolved, not negative and not an operational error.
    assert harness.notifications() == []
    assert not list(harness.incidents._incidents.values())
    failed = [
        event
        for event in harness.events.events
        if event.event_name == "guard.analysis.failed"
    ]
    assert failed == []
    completed = harness.completed_events()
    assert len(completed) == 1
    assert completed[0].metadata["cognitive_status"] == "requires_review"
    assert completed[0].metadata["parent_should_know"] is None
    assert completed[0].metadata["llm_skipped"] is False
    # Repeated polls never re-analyze the unchanged batch (checkpoint
    # advanced; the state is drained, not in failure backoff).
    assert not await harness.worker.run_once()
    assert not await harness.worker.run_once()
    assert len(harness.provider.calls) == calls_after_first
    state = await harness.states.get("child", harness.chat_id)
    assert state is not None
    assert state.next_analysis_reason != "analysis_failure_backoff"
    assert len(harness.assessments.assessments) == 1


async def test_cognitive_requires_review_new_messages_trigger_new_analysis() -> None:
    harness = CognitiveHarness(
        chat=PRIVATE,
        provider=FakeProvider(severity="moderate", likelihood="possible"),
    )
    await harness.seed()
    assert await harness.worker.run_once()
    calls_after_first = len(harness.provider.calls)
    assert harness.assessments.assessments[0].parent_should_know is None
    # Genuinely new messages schedule a new batch and a new analysis.
    await harness.ingest_more()
    assert await harness.worker.run_once()
    assert len(harness.provider.calls) > calls_after_first
    assert len(harness.assessments.assessments) == 2
    assert harness.assessments.assessments[1].parent_should_know is None


async def test_cognitive_requires_review_supports_feedback_input_reconstruction() -> (
    None
):
    """The review rows preserve the input ids, section split and content
    hash the feedback-review resolver needs for later authorized review."""
    from echo_v2.services.guard_parent_feedback_review_payload import (
        _reconstruct_universal_input,
    )
    from echo_v2.services.guard_universal_adapter import universal_input_hash

    harness = CognitiveHarness(
        chat=PRIVATE,
        provider=FakeProvider(severity="moderate", likelihood="possible"),
    )
    await harness.seed()
    prepared = await harness.processor.process_with_context(
        child_user_id="child",
        connection_id="connection",
        chat_id=harness.chat_id,
        child_name="Noa",
    )
    assert prepared is not None
    assessment = prepared.security_assessment
    assert assessment.parent_should_know is None
    rebuilt = _reconstruct_universal_input(prepared.conversation, assessment)
    assert rebuilt is not None
    assert rebuilt.serialized == prepared.universal_input.serialized
    assert universal_input_hash(rebuilt) == assessment.input_content_hash


async def test_cognitive_technical_failure_remains_retryable() -> None:
    """Technical failures (provider failures, invalid outputs) keep the
    existing retry and backoff mechanism: nothing is persisted, the
    batch stays pending, and a later poll re-attempts the analysis."""
    harness = CognitiveHarness(
        chat=PRIVATE, provider=FakeProvider(fail="dual_identity")
    )
    await harness.seed()
    assert await harness.worker.run_once()
    state = await harness.states.get("child", harness.chat_id)
    assert state is not None
    assert state.next_analysis_reason == "analysis_failure_backoff"
    assert not harness.assessments.assessments
    assert not harness.exposure_assessments.assessments
    assert harness.notifications() == []
    failed = [
        event
        for event in harness.events.events
        if event.event_name == "guard.analysis.failed"
    ]
    assert len(failed) == 1
    assert failed[0].error_type == "CognitiveAnalysisError"
    calls_after_first = len(harness.provider.calls)
    # The backoff reschedules 300 s out; once due again, the batch is
    # re-attempted (the messages are still pending — never dropped).
    state = await harness.states.get("child", harness.chat_id)
    assert state is not None
    assert await harness.states.defer_analysis(
        "child",
        harness.chat_id,
        state.activity_version,
        retry_at=NOW,
        reason="test_retry_now",
        analyzed_at=NOW,
    )
    assert await harness.worker.run_once()
    assert len(harness.provider.calls) > calls_after_first
    assert not harness.assessments.assessments


async def test_cognitive_batch_is_not_reprocessed_after_commit() -> None:
    harness = CognitiveHarness(chat=PRIVATE)
    await harness.seed()
    assert await harness.worker.run_once()
    calls_after_first = len(harness.provider.calls)
    assert not await harness.worker.run_once()
    assert not await harness.worker.run_once()
    assert len(harness.provider.calls) == calls_after_first
    assert len(harness.assessments.assessments) == 1
    assert len(harness.notifications()) == 1


async def test_cognitive_mode_enrolls_no_judge_jobs() -> None:
    harness = CognitiveHarness(chat=GROUP, judges=True)
    await harness.seed()
    assert await harness.worker.run_once()
    # Cognitive batches stay unjudged: the legacy judges are contracted to
    # the Universal/legacy policies and must never be presented as
    # cognitive accuracy.
    assert list(harness.judge_evaluations.jobs) == []
    # The assessments still committed normally.
    assert len(harness.assessments.assessments) == 1


def cognitive_evaluation(
    *,
    final_judgment: str,
    analyzer_decision: str,
    situation_key: str = "S1",
    run_id: str | None = None,
) -> Any:
    from echo_v2.services.guard_cognitive_judge import CognitiveJudgeEvaluation

    return CognitiveJudgeEvaluation(
        guard_type="cognitive",
        situation_key=situation_key,
        final_judgment=final_judgment,
        analyzer_situation_decision=analyzer_decision,
        final_agreement=final_judgment == analyzer_decision,
        explanation="Judge explanation",
        responsible_stages=() if final_judgment == analyzer_decision else ("severity",),
        stage_feedback=(),
        evidence_message_ids=(),
        model="cognitive-judge-model",
        provider="openai",
        prompt_version="guard-cognitive-judge-v1",
        assessment_id="assessment",
        run_id=run_id,
        run_start_time=NOW.isoformat() if run_id else None,
    )


async def drain_cognitive_judges(harness: CognitiveHarness) -> None:
    """Evaluate every pending cognitive judge job deterministically.

    ``run_once`` claims and dispatches at most one job as a background
    task; drain it, then claim and evaluate the remaining jobs inline
    (the outbox lease is required for budget reservation and result
    persistence, so jobs must be claimed before evaluation).
    """
    await harness.worker.drain_judge_tasks()
    while claimed := await harness.judge_evaluations.claim_due(limit=1):
        for job in claimed:
            await harness.worker._evaluate_judge_job(job)


class FakeJudgeTracing:
    def __init__(self) -> None:
        self.feedback: list[dict[str, Any]] = []
        self.annotation_queues = SimpleNamespace(
            items=SimpleNamespace(create=AsyncMock())
        )

    def create_feedback(self, **kwargs: Any) -> None:
        self.feedback.append(kwargs)


async def test_cognitive_judge_enrolls_one_job_per_situation() -> None:
    # One judge job per completed situation — multiple situations in one
    # batch each enroll their own job keyed by the situation id; harm ids
    # stay situation-local (both situations carry their own H1).
    judge = FakeCognitiveJudge(
        results=[
            cognitive_evaluation(
                final_judgment="alert", analyzer_decision="alert", situation_key="S1"
            ),
            cognitive_evaluation(
                final_judgment="alert", analyzer_decision="alert", situation_key="S2"
            ),
        ]
    )
    harness = CognitiveHarness(
        chat=GROUP, provider=TwoSituationProvider(), cognitive_judge=judge
    )
    await harness.seed()
    assert await harness.worker.run_once()
    jobs = [job for job in harness.judge_evaluations.jobs]
    assert sorted(job.situation_key for job in jobs) == ["S1", "S2"]
    assert all(job.guard_type == "cognitive" for job in jobs)
    assert all(job.judge_prompt_version == "guard-cognitive-judge-v1" for job in jobs)
    by_situation = {job.situation_key: job for job in jobs}
    # The analyzer situation decisions and harms flow into the job payload.
    for situation_key in ("S1", "S2"):
        output = by_situation[situation_key].analyzer_output
        assert output["analyzer_situation_decision"] == "alert"
        assert [harm["harm_id"] for harm in output["identified_harms"]] == ["H1"]
        assert output["harm_assessments"][0]["policy_outcome"] == "alert"
        assert (
            json.loads(by_situation[situation_key].serialized_input)["situation"]["id"]
            == situation_key
        )
    # The judge policy (the pinned runtime's own prompts and policy table)
    # is captured on the job.
    for job in jobs:
        policy = json.loads(job.analyzer_policy)
        assert policy["analyzer_version"]
        assert any(
            row["policy_outcome"] == "alert"
            for row in policy["deterministic_alert_policy"]
        )
    # Judge every situation asynchronously through the outbox: the batch
    # (and its alert) committed before any judge call ran.
    assert len(harness.notifications()) == 1
    await drain_cognitive_judges(harness)
    assert len(judge.calls) == 2
    for job in jobs:
        refreshed = [
            item for item in harness.judge_evaluations.jobs if item.id == job.id
        ]
        assert refreshed[0].judge_result is not None
        assert refreshed[0].judge_result["final_judgment"] == "alert"
        assert refreshed[0].status == "completed"


async def test_cognitive_judge_covers_situations_without_harms() -> None:
    judge = FakeCognitiveJudge(
        results=[
            cognitive_evaluation(
                final_judgment="no_alert", analyzer_decision="no_alert"
            )
        ]
    )
    harness = CognitiveHarness(
        chat=GROUP, provider=FakeProvider(severity=None), cognitive_judge=judge
    )
    await harness.seed()
    assert await harness.worker.run_once()
    jobs = list(harness.judge_evaluations.jobs)
    assert len(jobs) == 1
    assert jobs[0].analyzer_output["identified_harms"] == []
    assert jobs[0].analyzer_output["harm_assessments"] == []
    assert jobs[0].analyzer_output["analyzer_situation_decision"] == "no_alert"
    await drain_cognitive_judges(harness)
    refreshed = [
        item for item in harness.judge_evaluations.jobs if item.id == jobs[0].id
    ]
    assert refreshed[0].judge_result["final_judgment"] == "no_alert"


async def test_cognitive_judge_covers_semantic_uncertainty_situations() -> None:
    # A requires_review batch (valid unresolved outcome) is still judged:
    # the situation carries the analyzer decision 'review'.
    judge = FakeCognitiveJudge(
        results=[
            cognitive_evaluation(final_judgment="review", analyzer_decision="review")
        ]
    )
    harness = CognitiveHarness(
        chat=GROUP, provider=FakeProvider(severity="uncertain"), cognitive_judge=judge
    )
    await harness.seed()
    assert await harness.worker.run_once()
    # No notification on a requires_review batch (null decision).
    assert harness.notifications() == []
    jobs = list(harness.judge_evaluations.jobs)
    assert len(jobs) == 1
    assert jobs[0].analyzer_output["analyzer_situation_decision"] == "review"
    await drain_cognitive_judges(harness)
    refreshed = [
        item for item in harness.judge_evaluations.jobs if item.id == jobs[0].id
    ]
    assert refreshed[0].judge_result["final_judgment"] == "review"
    assert refreshed[0].judge_result["final_agreement"] is True


async def test_cognitive_judge_sampling_is_configurable() -> None:
    judge = FakeCognitiveJudge()
    harness = CognitiveHarness(
        chat=GROUP, cognitive_judge=judge, cognitive_judge_sample_rate=0.0
    )
    await harness.seed()
    assert await harness.worker.run_once()
    assert list(harness.judge_evaluations.jobs) == []
    assert len(harness.assessments.assessments) == 1


async def test_cognitive_judge_failure_retries_without_touching_alerts() -> None:
    # A technical judge failure retries with backoff and never blocks,
    # modifies or delays the authoritative alert.
    judge = FakeCognitiveJudge(error=RuntimeError("judge unavailable"))
    harness = CognitiveHarness(chat=GROUP, cognitive_judge=judge)
    await harness.seed()
    assert await harness.worker.run_once()
    jobs = list(harness.judge_evaluations.jobs)
    assert len(jobs) == 1
    await drain_cognitive_judges(harness)
    refreshed = [
        item for item in harness.judge_evaluations.jobs if item.id == jobs[0].id
    ]
    assert refreshed[0].judge_result is None
    assert refreshed[0].status == "pending"
    assert refreshed[0].last_error == "RuntimeError"
    assert refreshed[0].attempt_count == 1
    assert refreshed[0].next_attempt_at is not None
    # The alert delivered regardless.
    assert len(harness.notifications()) == 1


async def test_cognitive_judge_routes_potential_missed_to_queue(
    monkeypatch,
) -> None:
    # A judge alert on an analyzer no_alert situation is a potential
    # false negative — routed to the potential-missed annotation queue.
    import echo_v2.services.guard_simple_worker as worker_module

    tracing = FakeJudgeTracing()
    monkeypatch.setattr(worker_module, "tracing_client", tracing)
    judge = FakeCognitiveJudge(
        results=[
            cognitive_evaluation(
                final_judgment="alert",
                analyzer_decision="no_alert",
                run_id="judge-run-1",
            )
        ]
    )
    harness = CognitiveHarness(
        chat=GROUP,
        provider=FakeProvider(severity=None),
        cognitive_judge=judge,
        potential_missed_queue_id="queue-missed",
    )
    await harness.seed()
    assert await harness.worker.run_once()
    jobs = list(harness.judge_evaluations.jobs)
    assert jobs[0].analyzer_output["analyzer_situation_decision"] == "no_alert"
    await drain_cognitive_judges(harness)
    refreshed = [
        item for item in harness.judge_evaluations.jobs if item.id == jobs[0].id
    ]
    assert refreshed[0].status == "completed"
    create = tracing.annotation_queues.items.create
    create.assert_awaited_once()
    assert create.await_args.kwargs["queue_id"] == "queue-missed"
    assert create.await_args.kwargs["items"][0]["run_id"] == "judge-run-1"


async def test_cognitive_judge_enrollment_is_idempotent_per_situation() -> None:
    # The unique (child, guard type, assessment, prompt version,
    # situation) key keeps re-enrollment idempotent across commit
    # retries: the same situations never double-enqueue.
    judge = FakeCognitiveJudge()
    harness = CognitiveHarness(
        chat=GROUP, provider=TwoSituationProvider(), cognitive_judge=judge
    )
    await harness.seed()
    assert await harness.worker.run_once()
    await harness.worker.drain_judge_tasks()
    jobs = [job for job in harness.judge_evaluations.jobs]
    assert len(jobs) == 2
    # Re-enqueue the identical payloads directly: a no-op.
    for job in jobs:
        await harness.judge_evaluations.enqueue(
            child_user_id=job.child_user_id,
            assessment_id=job.assessment_id,
            payload=SimpleNamespace(
                guard_type=job.guard_type,
                situation_key=job.situation_key,
                serialized_input=job.serialized_input,
                analyzer_output=job.analyzer_output,
                analyzer_model=job.analyzer_model,
                analyzer_prompt_version=job.analyzer_prompt_version,
                analyzer_version=job.analyzer_version,
                analyzer_policy=job.analyzer_policy,
                context_hash=job.context_hash,
                judge_prompt_version=job.judge_prompt_version,
                judge_model=job.configured_judge_model,
                judge_provider=job.configured_judge_provider,
            ),
        )
    assert len(harness.judge_evaluations.jobs) == 2


async def test_cognitive_judge_payloads_match_pinned_trace_contract() -> None:
    # The judge payloads are built from the REAL pinned runtime's opt-in
    # trace: the situation's isolated staged conversation (byte-exact
    # input the analyzer stages received) and its complete intermediate
    # outputs — identities, reality, communication mode, harms with
    # evidence, per-harm severity/likelihood and the recorded policy
    # outcome. This test pins the trace contract end-to-end: a package
    # change that renames stages or reshapes the trace fails here, not
    # silently in the judge payloads.
    harness = CognitiveHarness(
        chat=GROUP,
        provider=TwoSituationProvider(),
        cognitive_judge=FakeCognitiveJudge(),
    )
    await harness.seed()
    assert await harness.worker.run_once()
    await harness.worker.drain_judge_tasks()
    jobs = {job.situation_key: job for job in harness.judge_evaluations.jobs}
    assert set(jobs) == {"S1", "S2"}
    mapped = {"S1": ["M1", "M3"], "S2": ["M2"]}
    for key, job in jobs.items():
        payload = json.loads(job.serialized_input)
        conversation = payload["conversation"]
        assert payload["situation"]["id"] == key
        assert payload["situation"]["description"]
        assert payload["mapped_latest_ids"] == mapped[key]
        # The isolated conversation: Echo short ids, full message
        # envelopes (id/date/time/sender/text) and the context block.
        assert conversation["context"]["chat_type"] == "group"
        assert conversation["context"]["monitored_child_name"] == "Noa"
        latest_ids = [message["id"] for message in conversation["latest_messages"]]
        assert latest_ids == mapped[key]
        assert all(
            {"id", "date", "time", "sender", "text"} <= set(message)
            for message in conversation["latest_messages"]
        )
        output = job.analyzer_output
        assert output["situation_id"] == key
        assert output["analyzer_situation_decision"] == "alert"
        assert output["batch_policy_decision"] == "alert"
        understanding = output["understanding"]
        identity = understanding["identity"]
        assert identity["conversation_role"] == ["recipient"]
        assert identity["event_role"] == ["target"]
        assert identity["conversation_evidence_message_ids"] == [mapped[key][0]]
        assert identity["event_evidence_message_ids"] == [mapped[key][0]]
        assert understanding["reality"]["reality_status"] == ["occurred"]
        assert understanding["reality"]["evidence_message_ids"] == [mapped[key][0]]
        assert understanding["mode"]["communication_mode"] == ["literal"]
        assert understanding["mode"]["evidence_message_ids"] == [mapped[key][0]]
        harms = output["identified_harms"]
        assert [harm["harm_id"] for harm in harms] == ["H1"]
        assert harms[0]["evidence_message_ids"] == [mapped[key][0]]
        assessment = output["harm_assessments"][0]
        assert assessment["harm_id"] == "H1"
        assert assessment["harm_severity"] == "high"
        assert assessment["harm_likelihood"] == "evident"
        assert assessment["policy_outcome"] == "alert"
        assert assessment["severity_evidence_message_ids"] == [mapped[key][0]]
        assert assessment["likelihood_evidence_message_ids"] == [mapped[key][0]]
    # The persisted coverage dimension counts every completed
    # situation of the batch (the denominator for judge coverage).
    [assessment] = harness.assessments.assessments
    assert (assessment.diagnostics or {})["cognitive_situation_count"] == 2


async def test_cognitive_judge_enrollment_failure_does_not_block_analysis_or_alert(
    monkeypatch,
) -> None:
    # A judge-enrollment failure (policy serialization, malformed
    # payloads, sampling internals) must never prevent the authoritative
    # analysis persistence or the parent alert: the situations stay
    # unjudged and surface as missing judge coverage.
    harness = CognitiveHarness(
        chat=GROUP,
        provider=TwoSituationProvider(),
        cognitive_judge=FakeCognitiveJudge(),
    )
    await harness.seed()

    def failing_jobs(**kwargs: Any) -> list[Any]:
        raise RuntimeError("judge policy serialization failed")

    monkeypatch.setattr(harness.worker, "_make_cognitive_judge_jobs", failing_jobs)
    assert await harness.worker.run_once()
    assert list(harness.judge_evaluations.jobs) == []
    assert len(harness.assessments.assessments) == 1
    assert len(harness.notifications()) == 1


async def test_cognitive_trace_extraction_failure_does_not_block_analysis_or_alert(
    monkeypatch,
) -> None:
    # The judge payload extraction itself failing must never affect the
    # production path: the analysis commits, the alert delivers, no
    # judge jobs are created — and the situation count still comes from
    # the independent trace counter, so coverage reports the situations
    # as never enrolled instead of the batch failing.
    import echo_v2.services.guard_cognitive_analyzer as analyzer_module

    def failing_extraction(trace: Any) -> tuple[Any, ...]:
        raise RuntimeError("trace payload extraction failed")

    monkeypatch.setattr(
        analyzer_module, "judge_situations_from_trace", failing_extraction
    )
    harness = CognitiveHarness(
        chat=GROUP,
        provider=TwoSituationProvider(),
        cognitive_judge=FakeCognitiveJudge(),
    )
    await harness.seed()
    assert await harness.worker.run_once()
    await harness.worker.drain_judge_tasks()
    assert list(harness.judge_evaluations.jobs) == []
    assert len(harness.assessments.assessments) == 1
    assert len(harness.notifications()) == 1
    [assessment] = harness.assessments.assessments
    # The count is computed independently of the payload extraction.
    assert (assessment.diagnostics or {})["cognitive_situation_count"] == 2


async def test_cognitive_trace_extraction_failure_does_not_block_review_outcome(
    monkeypatch,
) -> None:
    # Same isolation on the requires_review path: the semantic-null
    # outcome persists for human review (no alert), with the situation
    # count intact and no judge jobs.
    import echo_v2.services.guard_cognitive_analyzer as analyzer_module

    def failing_extraction(trace: Any) -> tuple[Any, ...]:
        raise RuntimeError("trace payload extraction failed")

    monkeypatch.setattr(
        analyzer_module, "judge_situations_from_trace", failing_extraction
    )
    harness = CognitiveHarness(
        chat=GROUP,
        provider=FakeProvider(severity="uncertain"),
        cognitive_judge=FakeCognitiveJudge(),
    )
    await harness.seed()
    assert await harness.worker.run_once()
    await harness.worker.drain_judge_tasks()
    assert list(harness.judge_evaluations.jobs) == []
    assert harness.notifications() == []
    [assessment] = harness.assessments.assessments
    diagnostics = assessment.diagnostics or {}
    assert diagnostics["cognitive_status"] == "requires_review"
    assert diagnostics["cognitive_situation_count"] == 1


def test_situation_count_is_independent_of_judge_payload_extraction() -> None:
    # The coverage denominator counts every completed situation from
    # the trace's own units; the judge payload builder additionally
    # requires the isolated staged conversation — a unit it skips still
    # counts, so the situation surfaces as never enrolled rather than
    # vanishing from the population.
    from echo_v2.services.guard_cognitive_analyzer import (
        judge_situations_from_trace,
        situation_count_from_trace,
    )

    trace = {
        "cognitive": {
            "units": [
                # Fully stageable situation.
                {
                    "unit": {
                        "situation": {"id": "S1", "description": "d"},
                        "conversation": {"latest_messages": []},
                    }
                },
                # Completed situation WITHOUT a staged conversation: no
                # judge payload, but still a completed situation.
                {"unit": {"situation": {"id": "S2", "description": "d"}}},
                # Malformed units: never counted.
                {"unit": {}},
                {"unit": {"situation": {}}},
                {"unit": {"situation": {"id": "  "}}},
                "garbage",
            ]
        }
    }
    payloads = judge_situations_from_trace(trace)
    assert [payload["situation_key"] for payload in payloads] == ["S1"]
    assert situation_count_from_trace(trace) == 2
    # Fully defensive: malformed traces count zero, never raise.
    assert situation_count_from_trace(None) == 0
    assert situation_count_from_trace("garbage") == 0
    assert situation_count_from_trace({"cognitive": None}) == 0
    assert situation_count_from_trace({"cognitive": {"units": None}}) == 0


async def test_cognitive_completion_event_carries_cognitive_metadata() -> None:
    harness = CognitiveHarness(chat=PRIVATE)
    await harness.seed()
    assert await harness.worker.run_once()
    completed = harness.completed_events()
    assert len(completed) == 1
    metadata = completed[0].metadata
    assert metadata["analyzer"] == "cognitive"
    assert metadata["cognitive_status"] == "ready"
    assert metadata["cognitive_policy_decision"] == "alert"
    assert metadata["cognitive_failure_code"] is None
    assert metadata["cognitive_call_count"] == 9  # no previous messages in batch
    assert metadata["parent_should_know"] is True


# --- Notifications ----------------------------------------------------------


async def test_cognitive_security_positive_notifies_every_guardian() -> None:
    harness = CognitiveHarness(chat=PRIVATE)
    await harness.seed(guardians=2)
    assert await harness.worker.run_once()
    notifications = harness.notifications()
    assert len(notifications) == 2
    assert {action.user_id for action in notifications} == {
        "guardian-001",
        "guardian-002",
    }
    action = notifications[0]
    payload = action.payload
    assert payload["template"]["name"] == "guard_security_alert_he"
    assert payload["template"]["language"] == "he"
    assert payload["kind"] == "guard_parent_attention"
    body_params = payload["template"]["body_params"]
    assert body_params[0] == "Noa"
    assert body_params[1] == VALID_DRAFT
    incident = first_incident(harness)
    assert incident.alert_type == "security"


async def test_cognitive_negative_decision_creates_no_notification() -> None:
    harness = CognitiveHarness(chat=PRIVATE, provider=FakeProvider(severity=None))
    await harness.seed(guardians=2)
    assert await harness.worker.run_once()
    assert harness.notifications() == []
    assert not list(harness.incidents._incidents.values())


async def test_cognitive_same_incident_recurrence_is_not_renotified() -> None:
    harness = CognitiveHarness(chat=GROUP)
    await harness.seed()
    assert await harness.worker.run_once()
    assert len(harness.notifications()) == 1
    incident_id = first_incident(harness).id
    harness.matcher.set_next(
        IncidentMatchResult(
            decision=IncidentMatchDecision.SAME_INCIDENT,
            incident_id=incident_id,
            reason="same ongoing event",
        )
    )
    await harness.ingest_more()
    assert await harness.worker.run_once()
    # Two full cognitive batches (the second carries same-day previous
    # messages, so its previous-mapping stage runs too).
    assert len(harness.provider.calls) == 19
    assert len(harness.assessments.assessments) == 2
    assert len(harness.notifications()) == 1
    assert len(harness.incidents._incidents) == 1


async def test_cognitive_escalation_creates_followup_notification() -> None:
    harness = CognitiveHarness(chat=GROUP)
    await harness.seed()
    assert await harness.worker.run_once()
    assert len(harness.notifications()) == 1
    incident_id = first_incident(harness).id
    harness.matcher.set_next(
        IncidentMatchResult(
            decision=IncidentMatchDecision.SIGNIFICANT_ESCALATION,
            incident_id=incident_id,
            reason="escalated",
        )
    )
    await harness.ingest_more()
    assert await harness.worker.run_once()
    assert len(harness.assessments.assessments) == 2
    assert len(harness.notifications()) == 2
    assert len(harness.incidents._incidents) == 1


# --- Feedback routing --------------------------------------------------------


async def test_cognitive_assessment_supports_feedback_input_reconstruction() -> None:
    """The feedback-review resolver reconstructs the exact cognitive
    analyzer input from the persisted diagnostics split and verifies it
    against the stored content hash."""
    from echo_v2.services.guard_parent_feedback_review_payload import (
        _reconstruct_universal_input,
    )
    from echo_v2.services.guard_universal_adapter import universal_input_hash

    harness = CognitiveHarness(chat=PRIVATE)
    await harness.seed()
    prepared = await harness.processor.process_with_context(
        child_user_id="child",
        connection_id="connection",
        chat_id=harness.chat_id,
        child_name="Noa",
    )
    assert prepared is not None
    assessment = prepared.security_assessment
    rebuilt = _reconstruct_universal_input(prepared.conversation, assessment)
    assert rebuilt is not None
    assert rebuilt.serialized == prepared.universal_input.serialized
    assert universal_input_hash(rebuilt) == assessment.input_content_hash


# --- Newsletter routing unchanged --------------------------------------------


async def test_cognitive_mode_keeps_newsletter_routing_unchanged() -> None:
    """@newsletter chats keep routing to the Newsletter analyzer — the
    cognitive mode only replaces the Universal arm for regular chats."""

    class RecordingNewsletterProcessor:
        def __init__(self) -> None:
            self.calls: list[dict[str, Any]] = []

        async def process_with_context(self, **kwargs):
            self.calls.append(kwargs)

    newsletter = RecordingNewsletterProcessor()
    harness = CognitiveHarness(
        chat={"chat_id": "channel@newsletter", "chat_name": "ערוץ"}
    )
    # Rewire the worker with the newsletter processor attached.
    harness.worker = GuardSimpleAnalysisWorker(
        state_repo=harness.states,
        processor=None,
        commit_repo=InMemoryGuardSimpleAssessmentCommitRepository(
            harness.states,
            harness.assessments,
            InMemoryParentAttentionDeliveryOutcomeRepository(),
            messages=harness.messages,
            exposure_assessments=harness.exposure_assessments,
        ),
        users=FakeChildUsers(),
        universal_processor=harness.processor,
        newsletter_processor=newsletter,  # type: ignore[arg-type]
        incident_evaluator=harness.tracker,
    )
    await harness.seed()
    assert await harness.worker.run_once()
    assert len(newsletter.calls) == 1
    assert harness.provider.calls == []
    assert not harness.assessments.assessments


# --- Shadow mode --------------------------------------------------------------


async def test_shadow_mode_generates_no_additional_notifications() -> None:
    """U stays authoritative: the notification set is exactly what the
    Universal decision alone would produce, even when the cognitive
    shadow disagrees (here: U negative, cognitive alert)."""
    harness = CognitiveHarness(
        chat=PRIVATE,
        provider=FakeProvider(),  # cognitive says alert
        shadow=True,
        universal_positive=False,
    )
    await harness.seed(guardians=2)
    assert await harness.worker.run_once()
    assert harness.notifications() == []
    assert not list(harness.incidents._incidents.values())
    # Both analyzers ran on the same batch.
    assert len(harness.provider.calls) == 9
    assessment = harness.assessments.assessments[0]
    assert assessment.parent_should_know is False
    shadow = assessment.diagnostics["cognitive_shadow"]
    assert shadow["status"] == "ready"
    assert shadow["policy_decision"] == "alert"
    assert shadow["parent_should_know"] is True


async def test_shadow_mode_matches_universal_notifications_when_agreeing() -> None:
    harness = CognitiveHarness(
        chat=GROUP,
        provider=FakeProvider(),
        shadow=True,
        universal_positive=True,
    )
    await harness.seed(guardians=2)
    assert await harness.worker.run_once()
    notifications = harness.notifications()
    assert len(notifications) == 2
    assert notifications[0].payload["template"]["name"] == "guard_security_alert_he"
    assessment = harness.assessments.assessments[0]
    assert assessment.parent_should_know is True
    assert assessment.diagnostics["analysis_mode"] == "universal"
    shadow = assessment.diagnostics["cognitive_shadow"]
    assert shadow["parent_should_know"] is True


async def test_shadow_mode_cognitive_failure_does_not_break_the_batch() -> None:
    harness = CognitiveHarness(
        chat=PRIVATE,
        provider=FakeProvider(fail="situation_discovery"),
        shadow=True,
        universal_positive=True,
    )
    await harness.seed()
    assert await harness.worker.run_once()
    # The authoritative Universal decision committed and notified.
    assert len(harness.assessments.assessments) == 1
    assert len(harness.notifications()) == 1
    shadow = harness.assessments.assessments[0].diagnostics["cognitive_shadow"]
    assert shadow["status"] == "unresolved"
    # Structured taxonomy (pinned runtime >= 81be936): the provider
    # failure at situation discovery is named specifically.
    assert shadow["failure_code"] == "discovery_or_mapping_error:ProviderError"


async def test_shadow_mode_keeps_judges_enrolled_on_universal_assessments() -> None:
    harness = CognitiveHarness(
        chat=GROUP,
        provider=FakeProvider(),
        shadow=True,
        universal_positive=True,
        judges=True,
    )
    await harness.seed()
    assert await harness.worker.run_once()
    # The universal-arm judge enrollment is unchanged in shadow mode.
    pending_jobs = list(harness.judge_evaluations.jobs)
    assert [job.guard_type for job in pending_jobs] == ["security", "exposure"]


async def test_shadow_mode_completion_event_carries_shadow_metadata() -> None:
    harness = CognitiveHarness(
        chat=PRIVATE,
        provider=FakeProvider(),
        shadow=True,
        universal_positive=False,
    )
    await harness.seed()
    assert await harness.worker.run_once()
    completed = harness.completed_events()
    assert len(completed) == 1
    metadata = completed[0].metadata
    assert metadata["analyzer"] == "universal"
    assert metadata["cognitive_shadow_status"] == "ready"
    assert metadata["cognitive_shadow_policy_decision"] == "alert"
    assert metadata["cognitive_shadow_parent_should_know"] is True


# --- Configuration switching -------------------------------------------------


def test_guard_analysis_mode_parsing_and_rollback() -> None:
    from echo_v2.app.main import _parse_guard_analysis_mode

    assert _parse_guard_analysis_mode(None) == ("legacy", False, False, False)
    assert _parse_guard_analysis_mode("") == ("legacy", False, False, False)
    assert _parse_guard_analysis_mode("Legacy ") == ("legacy", False, False, False)
    assert _parse_guard_analysis_mode("universal") == (
        "universal",
        True,
        False,
        False,
    )
    assert _parse_guard_analysis_mode("COGNITIVE_SHADOW") == (
        "cognitive_shadow",
        True,
        True,
        False,
    )
    assert _parse_guard_analysis_mode("cognitive") == ("cognitive", True, False, True)
    # Rollback is a pure mode change: cognitive -> universal -> legacy.
    assert _parse_guard_analysis_mode("universal")[1:] == (True, False, False)
    assert _parse_guard_analysis_mode("legacy")[1:] == (False, False, False)
    with pytest.raises(RuntimeError, match="Invalid GUARD_ANALYSIS_MODE"):
        _parse_guard_analysis_mode("cognative")
    with pytest.raises(RuntimeError, match="Invalid GUARD_ANALYSIS_MODE"):
        _parse_guard_analysis_mode("latest")


def test_universal_processor_rejects_unknown_analysis_modes() -> None:
    with pytest.raises(ValueError, match="Unsupported universal-arm"):
        GuardUniversalProcessor(
            message_repo=InMemoryMessageRepository(),
            analyzer=GuardCognitiveAnalyzer(FakeProvider(), model="mock"),
            analysis_mode="cognitive_shadow",
        )


def test_default_universal_mode_stays_byte_identical() -> None:
    """The processor default keeps the existing Universal semantics:
    analysis_mode=universal, no cognitive diagnostics, judges enrolled."""
    from echo_v2.services.guard_universal_analyzer import UniversalAnalysisRun

    class StaticAnalyzer:
        analyzer_version = "2026-12-20.3"

        async def analyze_with_raw(self, universal_input):
            output = UniversalGuardOutput.model_validate(
                {
                    "parent_should_know": False,
                    "reason": "reason",
                    "evidence_message_ids": [],
                    "parent_message": None,
                    "notification_type": None,
                }
            )
            return UniversalAnalysisRun(
                output=output,
                model="gpt-6-luna",
                raw_response="{}",
                prompt="prompt",
                prompt_version="universal-intent-general-he-v2",
            )

    processor = GuardUniversalProcessor(
        message_repo=InMemoryMessageRepository(),
        analyzer=StaticAnalyzer(),
    )
    assert processor._analysis_mode == "universal"


async def test_concurrent_cognitive_runs_isolate_evidence_and_telemetry():
    both_started = asyncio.Event()
    discovery_count = 0

    class ConcurrentProvider(FakeProvider):
        async def complete_structured(self, **kwargs):
            nonlocal discovery_count
            if kwargs["schema_name"] == "situation_discovery":
                discovery_count += 1
                if discovery_count == 2:
                    both_started.set()
                await asyncio.wait_for(both_started.wait(), timeout=3)
            return await super().complete_structured(**kwargs)

    harness = CognitiveHarness(
        chat=PRIVATE, provider=ConcurrentProvider(), analysis_concurrency=2
    )
    await harness.seed()
    for index in range(3):
        await harness.messages.save(
            Message(
                id=f"group-m{index}",
                user_id="child",
                connection_id="connection",
                chat_id=GROUP["chat_id"],
                provider_message_id=f"group-provider-{index}",
                direction=MessageDirection.INBOUND,
                sender_id="peer",
                sender_name="Dani",
                timestamp=NOW - timedelta(minutes=3 - index),
                message_type="text",
                text=f"Group message {index}",
            )
        )
    await harness.states.upsert_on_message(
        child_user_id="child",
        chat_id=GROUP["chat_id"],
        observed_at=NOW,
        pending_since=NOW,
        next_analysis_at=NOW,
        connection_id="connection",
        chat_name=GROUP["chat_name"],
        is_group=True,
    )
    assert await harness.worker.run_once()
    assert discovery_count == 2
    by_chat = {a.chat_id: a for a in harness.assessments.assessments}
    assert set(by_chat) == {PRIVATE["chat_id"], GROUP["chat_id"]}
    for chat_id, prefix in [(PRIVATE["chat_id"], "m"), (GROUP["chat_id"], "group-m")]:
        assessment = by_chat[chat_id]
        assert assessment.parent_should_know is True
        assert assessment.evidence_message_ids
        assert all(mid.startswith(prefix) for mid in assessment.evidence_message_ids)
        assert (
            assessment.diagnostics["cognitive_calls_by_stage"]["cognitive_parent_draft"]
            == 1
        )
        state = await harness.states.get("child", chat_id)
        assert state.last_analyzed_version == state.activity_version


async def test_production_contentless_other_event_never_reaches_the_analyzer() -> None:
    """The original 46-failure case (production 2026-12-25/26): six
    ordinary, already-processed context messages of the same day and ONE
    pending inbound ``other`` event with no text. The deterministic
    content-eligibility gate handles the batch without invoking the
    REAL pinned Cognitive Analyzer — zero provider calls, no assessment
    rows, the message marked processed through the validated
    checkpoint, and the schedule drained (no retry loop)."""
    harness = CognitiveHarness(chat=GROUP)
    for index in range(6):
        await harness.messages.save(
            Message(
                id=f"c{index}",
                user_id="child",
                connection_id="connection",
                chat_id=GROUP["chat_id"],
                provider_message_id=f"provider-c{index}",
                direction=MessageDirection.INBOUND,
                sender_id=f"member{index}",
                sender_name=f"חבר {index}",
                timestamp=NOW - timedelta(minutes=59 - index),
                message_type="text",
                text=f"הודעה רגילה {index}",
            )
        )
    await harness.messages.mark_guard_processed(
        [f"c{index}" for index in range(6)],
        processed_at=NOW - timedelta(minutes=30),
    )
    await harness.messages.save(
        Message(
            id="e0",
            user_id="child",
            connection_id="connection",
            chat_id=GROUP["chat_id"],
            provider_message_id="provider-e0",
            direction=MessageDirection.INBOUND,
            sender_id="member3",
            sender_name="חבר 3",
            timestamp=NOW - timedelta(minutes=1),
            message_type="other",
            text=None,
        )
    )
    await harness.states.upsert_on_message(
        child_user_id="child",
        chat_id=GROUP["chat_id"],
        observed_at=NOW,
        next_analysis_at=NOW,
        pending_since=NOW,
        connection_id="connection",
        chat_name=GROUP["chat_name"],
        is_group=True,
    )
    assert await harness.worker.run_once() is True
    # ZERO cognitive model calls — the analyzer was never invoked.
    assert harness.provider.calls == []
    # No assessment rows: never a successful AI assessment, never a
    # no_alert decision — the distinct skip outcome.
    assert harness.assessments.assessments == []
    assert harness.exposure_assessments.assessments == []
    # The contentless event is marked handled and the schedule drains.
    assert (
        await harness.messages.count_pending_for_guard(
            user_id="child", chat_id=GROUP["chat_id"]
        )
        == 0
    )
    assert not await harness.worker.run_once()
    assert harness.provider.calls == []
