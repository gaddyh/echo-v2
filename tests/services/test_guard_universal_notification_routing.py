"""End-to-end Universal-mode notification routing tests.

Full pipeline: seeded messages → worker (universal mode, stubbed LLM
decision) → adapter → atomic commit → REAL IncidentTracker → scheduled
notification actions. Verifies per decision type (security / exposure /
negative) and per channel (private / group):

- the scheduled WhatsApp template name and language,
- the Hebrew parent-facing body,
- exactly one notification per guardian (no duplicates across polls,
  re-evaluations or incident recurrences),
- private Exposure notifications never use the group-specific exposure
  template copy.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from echo_v2.domain.chat import Message
from echo_v2.domain.scheduling import ScheduledAction, ScheduledActionStatus
from echo_v2.persistence.alerted_incident_repository import (
    InMemoryAlertedIncidentRepository,
)
from echo_v2.persistence.chat_repositories import InMemoryMessageRepository
from echo_v2.persistence.guard_repositories import InMemoryGuardChatStateRepository
from echo_v2.persistence.guard_simple_repositories import (
    InMemoryGuardSimpleAssessmentCommitRepository,
    InMemoryGuardSimpleAssessmentRepository,
)
from echo_v2.persistence.parent_attention_delivery import (
    InMemoryParentAttentionDeliveryOutcomeRepository,
)
from echo_v2.persistence.scheduled_actions import ScheduledActionRepository
from echo_v2.ports.whatsapp import MessageDirection
from echo_v2.services.guard_simple_worker import GuardSimpleAnalysisWorker
from echo_v2.services.guard_universal_analyzer import UniversalAnalysisRun
from echo_v2.services.guard_universal_processor import GuardUniversalProcessor
from echo_v2.services.incident_matcher import (
    IncidentMatchDecision,
    IncidentMatcher,
    IncidentMatchResult,
    MatcherAssessment,
)
from echo_v2.services.incident_tracker import IncidentTracker

pytestmark = pytest.mark.asyncio
# Live timestamps: the tracker evaluates against wall-clock time, so a
# fixed past date would auto-close incidents as stale between batches.
NOW = datetime.now(timezone.utc)
HEBREW = re.compile(r"[\u0590-\u05FF]")


class FakeChildUsers:
    async def get_user_info_by_id(self, user_id: str):
        return "+972501234567", "Noa"


class FakeGuardianPhones:
    async def get_phone_by_id(self, user_id: str) -> str | None:
        return f"+9725000{user_id[-6:]}" if user_id.startswith("guardian") else None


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


class StubDecisionAnalyzer:
    """One canned Universal decision per batch."""

    def __init__(
        self,
        *,
        parent_should_know: bool = True,
        notification_type: str | None = "security",
        parent_message: str = "נועה מקבלת איומים חוזרים בשיחה פרטית.",
    ) -> None:
        self.parent_should_know = parent_should_know
        self.notification_type = notification_type
        self.parent_message = parent_message
        self.calls: list[Any] = []
        self.analyzer_version = "2026-12-20.3"

    async def analyze_with_raw(self, universal_input) -> UniversalAnalysisRun:
        from echo_v2.services.guard_universal_analyzer import (
            UniversalGuardOutput,
            universal_guard_prompt_for,
        )

        self.calls.append(universal_input)
        latest = min(universal_input.latest_short_ids)
        output = UniversalGuardOutput.model_validate(
            {
                "parent_should_know": self.parent_should_know,
                "reason": "reason",
                "evidence_message_ids": [latest] if self.parent_should_know else [],
                "parent_message": self.parent_message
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


class RoutingHarness:
    """Universal worker + REAL IncidentTracker over in-memory repos."""

    def __init__(self, *, analyzer: StubDecisionAnalyzer, chat: dict[str, Any]) -> None:
        from echo_v2.persistence.guard_exposure_repositories import (
            InMemoryGuardExposureAssessmentRepository,
        )
        from echo_v2.persistence.guard_repositories import (
            InMemoryGuardianChildLinkRepository,
        )

        self.analyzer = analyzer
        self.chat_id = chat["chat_id"]
        self.chat_name = chat["chat_name"]
        self.is_group = chat["chat_id"].endswith("@g.us")
        self.messages = InMemoryMessageRepository()
        self.states = InMemoryGuardChatStateRepository()
        self.assessments = InMemoryGuardSimpleAssessmentRepository()
        self.exposure_assessments = InMemoryGuardExposureAssessmentRepository()
        self.matcher = FakeMatcher()
        self.incidents = InMemoryAlertedIncidentRepository()
        self.links = InMemoryGuardianChildLinkRepository()
        self.scheduling = FakeScheduling()
        self.tracker = IncidentTracker(
            matcher=self.matcher,
            incidents=self.incidents,
            links=self.links,
            users=FakeGuardianPhones(),
            scheduling=self.scheduling,
            enabled=True,
        )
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
                messages=self.messages,
                exposure_assessments=self.exposure_assessments,
            ),
            users=FakeChildUsers(),
            universal_processor=self.processor,
            incident_evaluator=self.tracker,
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
        base = len(
            await self.messages.list_pending_for_guard(
                user_id="child", chat_id=self.chat_id, limit=100
            )
        )
        del base  # message ids continue from the initial seed
        existing = 3
        for index in range(existing, existing + count):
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


class FakeTimezoneResolver:
    async def get_timezone(self, child_user_id: str) -> str | None:
        return "Asia/Jerusalem"


PRIVATE = {"chat_id": "peer@c.us", "chat_name": "דניאל"}
GROUP = {"chat_id": "class@g.us", "chat_name": "הכיתה שלנו"}


def first_incident(harness: RoutingHarness):
    incidents = list(harness.incidents._incidents.values())
    assert incidents
    return incidents[0]


def notification_of(harness: RoutingHarness) -> ScheduledAction:
    notifications = harness.notifications()
    assert len(notifications) == 1, [n.id for n in notifications]
    return notifications[0]


async def test_security_positive_private_routes_security_template() -> None:
    harness = RoutingHarness(
        analyzer=StubDecisionAnalyzer(notification_type="security"), chat=PRIVATE
    )
    await harness.seed()
    assert await harness.worker.run_once()
    action = notification_of(harness)
    payload = action.payload
    template = payload["template"]
    assert template["name"] == "guard_security_alert_he"
    assert template["language"] == "he"
    assert payload["kind"] == "guard_parent_attention"
    body_params = template["body_params"]
    assert body_params[0] == "Noa"
    assert HEBREW.search(body_params[1])
    assert body_params[1] == "נועה מקבלת איומים חוזרים בשיחה פרטית."
    incident = first_incident(harness)
    assert incident.alert_type == "security"


async def test_security_positive_group_routes_security_template() -> None:
    harness = RoutingHarness(
        analyzer=StubDecisionAnalyzer(notification_type="security"), chat=GROUP
    )
    await harness.seed()
    assert await harness.worker.run_once()
    action = notification_of(harness)
    assert action.payload["template"]["name"] == "guard_security_alert_he"
    assert action.payload["kind"] == "guard_parent_attention"
    assert first_incident(harness).alert_type == "security"


async def test_exposure_positive_group_routes_group_exposure_template() -> None:
    harness = RoutingHarness(
        analyzer=StubDecisionAnalyzer(notification_type="exposure"), chat=GROUP
    )
    await harness.seed()
    assert await harness.worker.run_once()
    action = notification_of(harness)
    payload = action.payload
    template = payload["template"]
    assert template["name"] == "guard_exposure_alert_he"
    assert template["language"] == "he"
    assert payload["kind"] == "guard_exposure_alert"
    body_params = template["body_params"]
    # Group exposure prefixes the group name and trims the trailing period.
    assert body_params[1].startswith("הכיתה שלנו: ")
    assert HEBREW.search(body_params[1])
    assert first_incident(harness).alert_type == "exposure"


async def test_exposure_positive_private_avoids_group_wording() -> None:
    harness = RoutingHarness(
        analyzer=StubDecisionAnalyzer(notification_type="exposure"), chat=PRIVATE
    )
    await harness.seed()
    assert await harness.worker.run_once()
    action = notification_of(harness)
    payload = action.payload
    template = payload["template"]
    # The approved exposure template copy is group-specific — a private
    # conversation renders through the personal-safety template instead.
    assert template["name"] != "guard_exposure_alert_he"
    assert template["name"] == "guard_security_alert_he"
    assert template["language"] == "he"
    # The alert type (incident stream, dedup, analytics) stays exposure.
    assert payload["kind"] == "guard_exposure_alert"
    assert first_incident(harness).alert_type == "exposure"
    body_params = template["body_params"]
    assert body_params[1] == "נועה מקבלת איומים חוזרים בשיחה פרטית."
    assert "קבוצה" not in body_params[1]
    assert HEBREW.search(body_params[1])


async def test_negative_decision_creates_no_notification() -> None:
    harness = RoutingHarness(
        analyzer=StubDecisionAnalyzer(parent_should_know=False), chat=PRIVATE
    )
    await harness.seed()
    assert await harness.worker.run_once()
    assert harness.notifications() == []
    assert not harness.incidents._incidents
    # The batch still committed: both mapped rows persisted as negatives.
    assert len(harness.assessments.assessments) == 1
    assert harness.assessments.assessments[0].parent_should_know is False
    assert harness.exposure_assessments.assessments[0].significant_exposure is False


async def test_negative_group_decision_creates_no_notification() -> None:
    harness = RoutingHarness(
        analyzer=StubDecisionAnalyzer(parent_should_know=False), chat=GROUP
    )
    await harness.seed()
    assert await harness.worker.run_once()
    assert harness.notifications() == []
    assert not harness.incidents._incidents


async def test_no_duplicate_notifications_across_polls() -> None:
    harness = RoutingHarness(
        analyzer=StubDecisionAnalyzer(notification_type="security"), chat=PRIVATE
    )
    await harness.seed()
    assert await harness.worker.run_once()
    first_count = len(harness.notifications())
    analyzer_calls = len(harness.analyzer.calls)
    # The schedule fully drained: later polls do nothing — no second
    # analyzer call, no second incident, no duplicate notification.
    assert not await harness.worker.run_once()
    assert not await harness.worker.run_once()
    assert len(harness.analyzer.calls) == analyzer_calls
    assert len(harness.notifications()) == first_count
    assert len(harness.incidents._incidents) == 1


async def test_no_duplicate_notifications_for_two_guardians() -> None:
    harness = RoutingHarness(
        analyzer=StubDecisionAnalyzer(notification_type="security"), chat=GROUP
    )
    await harness.seed(guardians=2)
    assert await harness.worker.run_once()
    notifications = harness.notifications()
    # Exactly one action per guardian, distinct users.
    assert len(notifications) == 2
    assert {action.user_id for action in notifications} == {
        "guardian-001",
        "guardian-002",
    }


async def test_reprocessed_assessment_is_not_renotified() -> None:
    harness = RoutingHarness(
        analyzer=StubDecisionAnalyzer(notification_type="security"), chat=PRIVATE
    )
    await harness.seed()
    assert await harness.worker.run_once()
    assessment = harness.assessments.assessments[0]
    assessment_id = assessment.id
    assert assessment_id
    # The same committed assessment reaching the tracker again (duplicate
    # delivery attempt / retry) is idempotent — already processed.
    result = await harness.tracker.evaluate_security(
        assessment=assessment, assessment_id=assessment_id
    )
    assert result == "already_processed"
    assert len(harness.notifications()) == 1


async def test_same_incident_recurrence_is_not_renotified() -> None:
    harness = RoutingHarness(
        analyzer=StubDecisionAnalyzer(notification_type="security"), chat=GROUP
    )
    await harness.seed()
    assert await harness.worker.run_once()
    assert len(harness.notifications()) == 1
    incident_id = first_incident(harness).id
    # A later batch reporting the same ongoing event: the matcher returns
    # SAME → the incident is updated, NO new notification is scheduled.
    harness.matcher.set_next(
        IncidentMatchResult(
            decision=IncidentMatchDecision.SAME_INCIDENT,
            incident_id=incident_id,
            reason="same ongoing event",
        )
    )
    await harness.ingest_more()
    assert await harness.worker.run_once()
    assert len(harness.analyzer.calls) == 2
    assert len(harness.assessments.assessments) == 2
    assert len(harness.notifications()) == 1
    assert len(harness.incidents._incidents) == 1


async def test_private_exposure_notification_kind_routes_exposure_feedback() -> None:
    """The kind (not the template copy) drives downstream feedback routing:
    private exposure keeps ``guard_exposure_alert`` so feedback and
    analytics semantics are unchanged while the parent sees non-group
    wording."""
    harness = RoutingHarness(
        analyzer=StubDecisionAnalyzer(notification_type="exposure"), chat=PRIVATE
    )
    await harness.seed()
    assert await harness.worker.run_once()
    action = notification_of(harness)
    assert action.payload["kind"] == "guard_exposure_alert"
    assert action.payload["template"]["name"] == "guard_security_alert_he"
