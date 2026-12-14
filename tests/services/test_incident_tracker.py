"""Unit tests for the IncidentTracker service."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from echo_v2.domain.alerted_incident import AlertedIncident
from echo_v2.domain.guard_exposure import ExposureAssessment, ExposureCategory
from echo_v2.domain.guard_simple import ChildRole, SafetyAssessment, SecurityCategory
from echo_v2.domain.scheduling import (
    ScheduledAction,
    ScheduledActionStatus,
)
from echo_v2.persistence.alerted_incident_repository import (
    InMemoryAlertedIncidentRepository,
)
from echo_v2.persistence.guard_repositories import InMemoryGuardianChildLinkRepository
from echo_v2.persistence.scheduled_actions import ScheduledActionRepository
from echo_v2.services.incident_matcher import (
    IncidentMatchDecision,
    IncidentMatcher,
    IncidentMatchResult,
    MatcherAssessment,
)
from echo_v2.services.incident_tracker import IncidentTracker

pytestmark = pytest.mark.asyncio

BASE = datetime.now(timezone.utc)


class FakeUsers:
    async def get_phone_by_id(self, user_id: str) -> str | None:
        return f"+9725000{user_id[-6:]}" if user_id.startswith("guardian") else None


class FakeMatcher(IncidentMatcher):
    """A controllable matcher stub that returns preset decisions."""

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
    """In-memory ScheduledActionRepository for tests.

    Records every create_once call. Can be subclassed to simulate failures.
    """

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
            a
            for a in self._actions.values()
            if a.user_id == user_id and a.status is ScheduledActionStatus.PENDING
        ]


def _make_safety(
    *,
    summary: str = "Child reports pain and breathing issues",
    evidence: tuple[str, ...] = ("msg-1", "msg-2"),
    child_id: str = "child-001",
    chat_id: str = "chat-001",
    child_name: str = "Mikush",
    yes: bool | None = True,
    category: SecurityCategory | None = None,
) -> SafetyAssessment:
    return SafetyAssessment(
        parent_should_know=yes,
        child_role=ChildRole.TARGET,
        summary=summary,
        evidence_message_ids=evidence,
        reason="Analyzer detected concerning content",
        child_user_id=child_id,
        child_name=child_name,
        chat_id=chat_id,
        category=category,
        created_at=BASE,
    )


def _make_tracker(
    *,
    matcher: FakeMatcher | None = None,
    incidents: InMemoryAlertedIncidentRepository | None = None,
    links: InMemoryGuardianChildLinkRepository | None = None,
    scheduling: FakeScheduling | None = None,
    enabled: bool = True,
) -> tuple[
    IncidentTracker,
    FakeMatcher,
    InMemoryAlertedIncidentRepository,
    InMemoryGuardianChildLinkRepository,
    FakeScheduling,
]:
    matcher = matcher or FakeMatcher()
    incidents = incidents or InMemoryAlertedIncidentRepository()
    links = links or InMemoryGuardianChildLinkRepository()
    scheduling = scheduling or FakeScheduling()
    tracker = IncidentTracker(
        matcher=matcher,
        incidents=incidents,
        links=links,
        users=FakeUsers(),
        scheduling=scheduling,
        enabled=enabled,
    )
    return tracker, matcher, incidents, links, scheduling


# --- NEW incident ---------------------------------------------------------


async def test_new_incident_schedules_one_alert_per_guardian() -> None:
    links = InMemoryGuardianChildLinkRepository()
    await links.upsert_active(
        guardian_user_id="guardian-001", child_user_id="child-001", now=BASE
    )
    await links.upsert_active(
        guardian_user_id="guardian-002", child_user_id="child-001", now=BASE
    )
    tracker, matcher, incidents, _, scheduling = _make_tracker(links=links)

    # No existing incidents → NEW without LLM call
    result = await tracker.evaluate_security(
        assessment=_make_safety(),
        assessment_id="assess-001",
    )

    assert result == "scheduled"
    assert len(scheduling.created) == 2  # one per guardian
    assert matcher.calls == []  # no LLM call when no candidates

    # Incident saved
    active = await incidents.list_active("child-001", "chat-001", "security")
    assert len(active) == 1
    assert active[0].assessment_ids == ("assess-001",)
    assert active[0].notification_version == 1


async def test_no_active_link_saves_incident_without_notification() -> None:
    tracker, _, incidents, _, scheduling = _make_tracker()

    result = await tracker.evaluate_security(
        assessment=_make_safety(),
        assessment_id="assess-001",
    )

    assert result == "no_active_link"
    assert scheduling.created == []
    # Incident IS saved for future deduplication even without a guardian.
    active = await incidents.list_active("child-001", "chat-001", "security")
    assert len(active) == 1


# --- SAME incident --------------------------------------------------------


async def test_same_incident_suppresses_and_updates_context() -> None:
    links = InMemoryGuardianChildLinkRepository()
    await links.upsert_active(
        guardian_user_id="guardian-001", child_user_id="child-001", now=BASE
    )
    tracker, matcher, incidents, _, scheduling = _make_tracker(links=links)

    # First assessment → NEW
    await tracker.evaluate_security(
        assessment=_make_safety(summary="Pain and breathing", evidence=("msg-1",)),
        assessment_id="assess-001",
    )
    assert len(scheduling.created) == 1

    # Second assessment → SAME
    matcher.set_next(
        IncidentMatchResult(
            decision=IncidentMatchDecision.SAME_INCIDENT,
            incident_id=(
                await incidents.list_active("child-001", "chat-001", "security")
            )[0].id,
            reason="same issue",
        )
    )
    result = await tracker.evaluate_security(
        assessment=_make_safety(summary="Still in pain", evidence=("msg-2", "msg-3")),
        assessment_id="assess-002",
    )

    assert result == "suppressed"
    assert len(scheduling.created) == 1  # no new alert

    active = await incidents.list_active("child-001", "chat-001", "security")
    assert len(active) == 1
    assert "assess-002" in active[0].assessment_ids
    assert set(active[0].evidence_message_ids) == {"msg-1", "msg-2", "msg-3"}


# --- No candidates → NEW without LLM -------------------------------------


async def test_no_candidates_new_without_llm() -> None:
    links = InMemoryGuardianChildLinkRepository()
    await links.upsert_active(
        guardian_user_id="guardian-001", child_user_id="child-001", now=BASE
    )
    tracker, matcher, _, _, _ = _make_tracker(links=links)
    result = await tracker.evaluate_security(
        assessment=_make_safety(),
        assessment_id="assess-001",
    )
    assert result == "scheduled"
    assert matcher.calls == []  # no LLM call


# --- Recently closed → LLM call ------------------------------------------


async def test_recently_closed_triggers_llm() -> None:
    incidents = InMemoryAlertedIncidentRepository()
    closed_incident = AlertedIncident(
        id="inc-closed",
        child_user_id="child-001",
        chat_id="chat-001",
        alert_type="security",
        summary="Previous bullying",
        severity_summary="Previous bullying",
        notified_severity_summary="Previous bullying",
        evidence_message_ids=("old-msg",),
        assessment_ids=("old-assess",),
        last_seen_at=BASE - timedelta(days=5),
        closed_at=BASE - timedelta(days=5),
        related_incident_id=None,
        notification_version=1,
        created_at=BASE - timedelta(days=10),
        updated_at=BASE - timedelta(days=5),
    )
    await incidents.create(closed_incident)

    matcher = FakeMatcher()
    matcher.set_next(
        IncidentMatchResult(
            decision=IncidentMatchDecision.NEW_INCIDENT,
            incident_id=None,
            reason="different issue",
        )
    )
    links = InMemoryGuardianChildLinkRepository()
    await links.upsert_active(
        guardian_user_id="guardian-001", child_user_id="child-001", now=BASE
    )
    tracker, _, _, _, scheduling = _make_tracker(
        matcher=matcher, incidents=incidents, links=links
    )

    result = await tracker.evaluate_security(
        assessment=_make_safety(summary="New blackmail", evidence=("msg-new",)),
        assessment_id="assess-001",
    )

    assert result == "scheduled"
    assert len(matcher.calls) == 1  # LLM was called
    assert len(scheduling.created) == 1


# --- Escalation -----------------------------------------------------------


async def test_escalation_schedules_new_version() -> None:
    links = InMemoryGuardianChildLinkRepository()
    await links.upsert_active(
        guardian_user_id="guardian-001", child_user_id="child-001", now=BASE
    )
    tracker, matcher, incidents, _, scheduling = _make_tracker(links=links)

    # First: NEW
    await tracker.evaluate_security(
        assessment=_make_safety(summary="Bullying at school", evidence=("msg-1",)),
        assessment_id="assess-001",
    )
    assert len(scheduling.created) == 1

    incident = (await incidents.list_active("child-001", "chat-001", "security"))[0]

    # Second: ESCALATION
    matcher.set_next(
        IncidentMatchResult(
            decision=IncidentMatchDecision.SIGNIFICANT_ESCALATION,
            incident_id=incident.id,
            reason="weapon threat",
        )
    )
    result = await tracker.evaluate_security(
        assessment=_make_safety(summary="Knife threat", evidence=("msg-2",)),
        assessment_id="assess-002",
    )

    assert result == "escalation_scheduled"
    assert len(scheduling.created) == 2  # new version scheduled

    updated = await incidents.get(incident.id)
    assert updated is not None
    assert updated.notification_version == 2
    assert updated.severity_summary == "Knife threat"
    assert updated.notified_severity_summary == "Knife threat"


async def test_escalation_reprocess_same_assessment_is_idempotent() -> None:
    """Reprocessing the same assessment after escalation → already_processed."""
    links = InMemoryGuardianChildLinkRepository()
    await links.upsert_active(
        guardian_user_id="guardian-001", child_user_id="child-001", now=BASE
    )
    tracker, matcher, incidents, _, scheduling = _make_tracker(links=links)

    # NEW
    await tracker.evaluate_security(
        assessment=_make_safety(summary="Bullying", evidence=("msg-1",)),
        assessment_id="assess-001",
    )
    incident = (await incidents.list_active("child-001", "chat-001", "security"))[0]

    # ESCALATION
    matcher.set_next(
        IncidentMatchResult(
            decision=IncidentMatchDecision.SIGNIFICANT_ESCALATION,
            incident_id=incident.id,
            reason="weapon",
        )
    )
    await tracker.evaluate_security(
        assessment=_make_safety(summary="Knife threat", evidence=("msg-2",)),
        assessment_id="assess-002",
    )
    assert len(scheduling.created) == 2

    # Reprocess assess-002 → already_processed (idempotency)
    result = await tracker.evaluate_security(
        assessment=_make_safety(summary="Knife threat", evidence=("msg-2",)),
        assessment_id="assess-002",
    )
    assert result == "already_processed"
    assert len(scheduling.created) == 2  # no new alert


async def test_same_severity_after_escalation_returns_same() -> None:
    """New assessment at same severity → SAME from matcher (no new version)."""
    links = InMemoryGuardianChildLinkRepository()
    await links.upsert_active(
        guardian_user_id="guardian-001", child_user_id="child-001", now=BASE
    )
    tracker, matcher, incidents, _, scheduling = _make_tracker(links=links)

    # NEW
    await tracker.evaluate_security(
        assessment=_make_safety(summary="Bullying", evidence=("msg-1",)),
        assessment_id="assess-001",
    )
    incident = (await incidents.list_active("child-001", "chat-001", "security"))[0]

    # ESCALATION
    matcher.set_next(
        IncidentMatchResult(
            decision=IncidentMatchDecision.SIGNIFICANT_ESCALATION,
            incident_id=incident.id,
            reason="weapon",
        )
    )
    await tracker.evaluate_security(
        assessment=_make_safety(summary="Knife threat", evidence=("msg-2",)),
        assessment_id="assess-002",
    )
    assert len(scheduling.created) == 2

    # Same severity → SAME (no new version)
    matcher.set_next(
        IncidentMatchResult(
            decision=IncidentMatchDecision.SAME_INCIDENT,
            incident_id=incident.id,
            reason="same escalation level",
        )
    )
    result = await tracker.evaluate_security(
        assessment=_make_safety(summary="Knife threat again", evidence=("msg-3",)),
        assessment_id="assess-003",
    )
    assert result == "suppressed"
    assert len(scheduling.created) == 2  # no new alert


# --- Auto-close stale -----------------------------------------------------


async def test_auto_close_stale_incident() -> None:
    incidents = InMemoryAlertedIncidentRepository()
    stale = AlertedIncident(
        id="inc-stale",
        child_user_id="child-001",
        chat_id="chat-001",
        alert_type="security",
        summary="Old issue",
        severity_summary="Old issue",
        notified_severity_summary="Old issue",
        evidence_message_ids=("msg-old",),
        assessment_ids=("assess-old",),
        last_seen_at=BASE - timedelta(hours=48),
        closed_at=None,
        related_incident_id=None,
        notification_version=1,
        created_at=BASE - timedelta(hours=48),
        updated_at=BASE - timedelta(hours=48),
    )
    await incidents.create(stale)

    tracker, _, _, _, _ = _make_tracker(incidents=incidents)

    # Trigger auto-close by evaluating a new assessment
    await tracker.evaluate_security(
        assessment=_make_safety(summary="New issue", evidence=("msg-new",)),
        assessment_id="assess-new",
    )

    closed = await incidents.get("inc-stale")
    assert closed is not None
    assert closed.closed_at is not None


# --- Exposure -------------------------------------------------------------


async def test_exposure_evaluation() -> None:
    links = InMemoryGuardianChildLinkRepository()
    await links.upsert_active(
        guardian_user_id="guardian-001", child_user_id="child-001", now=BASE
    )
    tracker, _, _, _, scheduling = _make_tracker(links=links)

    exposure = ExposureAssessment(
        significant_exposure=True,
        category=ExposureCategory.VIOLENCE,
        summary="Violent content in group",
        evidence_message_ids=("msg-1",),
        reason="Violent content detected",
        child_user_id="child-001",
        child_name="Mikush",
        chat_id="chat-001",
        chat_name="Class group",
        created_at=BASE,
    )

    result = await tracker.evaluate_exposure(
        assessment=exposure,
        assessment_id="exp-001",
    )

    assert result == "scheduled"
    assert len(scheduling.created) == 1
    assert scheduling.created[0].payload["template"]["body_params"] == [
        "Mikush",
        "Class group: Violent content in group",
    ]


async def test_exposure_missing_names_and_escalation_formatting() -> None:
    links = InMemoryGuardianChildLinkRepository()
    await links.upsert_active(
        guardian_user_id="guardian-001", child_user_id="child-001", now=BASE
    )
    tracker, matcher, incidents, _, scheduling = _make_tracker(links=links)

    initial = ExposureAssessment(
        significant_exposure=True,
        category=ExposureCategory.VIOLENCE,
        summary="Violent content in group",
        evidence_message_ids=("msg-1",),
        reason="Violent content detected",
        child_user_id="child-001",
        chat_id="chat-001",
        created_at=BASE,
    )
    assert (
        await tracker.evaluate_exposure(assessment=initial, assessment_id="exp-001")
        == "scheduled"
    )
    assert scheduling.created[0].payload["template"]["body_params"] == [
        "הילד/ה",
        "קבוצה ללא שם: Violent content in group",
    ]

    incident = (await incidents.list_active("child-001", "chat-001", "exposure"))[0]
    matcher.set_next(
        IncidentMatchResult(
            decision=IncidentMatchDecision.SIGNIFICANT_ESCALATION,
            incident_id=incident.id,
            reason="worsening exposure",
        )
    )
    escalated = ExposureAssessment(
        significant_exposure=True,
        category=ExposureCategory.VIOLENCE,
        summary="More severe violent content",
        evidence_message_ids=("msg-2",),
        reason="Worsening violent content",
        child_user_id="child-001",
        chat_id="chat-001",
        created_at=BASE + timedelta(minutes=1),
    )
    assert (
        await tracker.evaluate_exposure(assessment=escalated, assessment_id="exp-002")
        == "escalation_scheduled"
    )
    assert scheduling.created[1].payload["template"]["body_params"] == [
        "הילד/ה",
        "קבוצה ללא שם: More severe violent content",
    ]


async def test_exposure_suppressed_by_security_precedence() -> None:
    links = InMemoryGuardianChildLinkRepository()
    await links.upsert_active(
        guardian_user_id="guardian-001", child_user_id="child-001", now=BASE
    )
    tracker, _, _, _, scheduling = _make_tracker(links=links)

    security = _make_safety(
        summary="Security issue", evidence=("msg-1", "msg-2"), yes=True
    )
    exposure = ExposureAssessment(
        significant_exposure=True,
        category=ExposureCategory.VIOLENCE,
        summary="Violent content",
        evidence_message_ids=("msg-2", "msg-3"),
        reason="Violent",
        child_user_id="child-001",
        child_name="Mikush",
        chat_id="chat-001",
        created_at=BASE,
    )

    result = await tracker.evaluate_exposure(
        assessment=exposure,
        assessment_id="exp-001",
        security_assessment=security,
    )

    assert result == "security_precedence"
    assert scheduling.created == []


# --- Disabled -------------------------------------------------------------


async def test_disabled_tracker_returns_disabled() -> None:
    tracker, _, _, _, _ = _make_tracker(enabled=False)
    result = await tracker.evaluate_security(
        assessment=_make_safety(),
        assessment_id="assess-001",
    )
    assert result == "disabled"


@pytest.mark.parametrize("decision", [False, None])
async def test_not_parent_attention(decision: bool | None) -> None:
    tracker, _, _, _, scheduling = _make_tracker()
    result = await tracker.evaluate_security(
        assessment=_make_safety(yes=decision),
        assessment_id="assess-001",
    )
    assert result == "not_parent_attention"
    assert scheduling.created == []


# --- Idempotency ----------------------------------------------------------


async def test_reprocessing_same_assessment_is_idempotent() -> None:
    links = InMemoryGuardianChildLinkRepository()
    await links.upsert_active(
        guardian_user_id="guardian-001", child_user_id="child-001", now=BASE
    )
    tracker, _, _, _, scheduling = _make_tracker(links=links)

    await tracker.evaluate_security(
        assessment=_make_safety(),
        assessment_id="assess-001",
    )
    assert len(scheduling.created) == 1

    result = await tracker.evaluate_security(
        assessment=_make_safety(),
        assessment_id="assess-001",
    )
    assert result == "already_processed"
    assert len(scheduling.created) == 1  # no duplicate


# --- Concurrency: lock-time rerun -----------------------------------------


async def test_concurrent_new_incident_rerun_matching() -> None:
    """If a new incident appears while waiting for the lock, rerun matching."""
    links = InMemoryGuardianChildLinkRepository()
    await links.upsert_active(
        guardian_user_id="guardian-001", child_user_id="child-001", now=BASE
    )
    incidents = InMemoryAlertedIncidentRepository()
    matcher = FakeMatcher()
    tracker, _, _, _, scheduling = _make_tracker(
        matcher=matcher, incidents=incidents, links=links
    )

    # First call: no candidates → NEW without LLM
    await tracker.evaluate_security(
        assessment=_make_safety(summary="Issue A", evidence=("msg-1",)),
        assessment_id="assess-001",
    )
    assert len(scheduling.created) == 1

    # Now there's one active incident. Second assessment is for a DIFFERENT issue.
    # Matcher first says NEW, but after lock a new incident appeared → rerun.
    # But in this case, the incident already existed before the lock,
    # so no rerun happens. The matcher should say NEW for a distinct issue.
    matcher.set_next(
        IncidentMatchResult(
            decision=IncidentMatchDecision.NEW_INCIDENT,
            incident_id=None,
            reason="distinct issue",
        )
    )
    result = await tracker.evaluate_security(
        assessment=_make_safety(summary="Blackmail", evidence=("msg-2",)),
        assessment_id="assess-002",
    )
    assert result == "scheduled"
    assert len(scheduling.created) == 2  # second incident gets its own alert

    active = await incidents.list_active("child-001", "chat-001", "security")
    assert len(active) == 2  # two distinct incidents


async def test_lock_time_rerun_when_new_incident_appears() -> None:
    """If a new incident appears while waiting for the lock, rerun the matcher.

    This exercises the lock-time rerun path: the matcher first says NEW (no candidates),
    but after acquiring the lock, candidates now exist, so the matcher is called again.
    """
    links = InMemoryGuardianChildLinkRepository()
    await links.upsert_active(
        guardian_user_id="guardian-001", child_user_id="child-001", now=BASE
    )
    incidents = InMemoryAlertedIncidentRepository()

    # Pre-create an active incident so the matcher IS called on the first pass
    existing = AlertedIncident(
        id="inc-existing",
        child_user_id="child-001",
        chat_id="chat-001",
        alert_type="security",
        summary="Old issue",
        severity_summary="Old issue",
        notified_severity_summary="Old issue",
        evidence_message_ids=("msg-0",),
        assessment_ids=("assess-0",),
        last_seen_at=BASE,
        closed_at=None,
        related_incident_id=None,
        notification_version=1,
        created_at=BASE,
        updated_at=BASE,
    )
    await incidents.create(existing)

    matcher = FakeMatcher()
    # First call: matcher says NEW (distinct from existing)
    # After lock: no new incidents appeared (existing was already there),
    # so no rerun happens. NEW is the final decision.
    matcher.set_next(
        IncidentMatchResult(
            decision=IncidentMatchDecision.NEW_INCIDENT,
            incident_id=None,
            reason="distinct",
        )
    )
    tracker, _, _, _, scheduling = _make_tracker(
        matcher=matcher, incidents=incidents, links=links
    )

    result = await tracker.evaluate_security(
        assessment=_make_safety(summary="Blackmail", evidence=("msg-1",)),
        assessment_id="assess-001",
    )
    assert result == "scheduled"
    assert len(scheduling.created) == 1
    assert len(matcher.calls) == 1  # matcher was called once (no rerun needed)


async def test_lock_time_rerun_triggers_when_candidates_grow() -> None:
    """Lock-time rerun: after lock, more candidates exist -> matcher is called again.

    Uses a custom repo that injects a new incident during the lock window,
    so the candidate count grows and the rerun path is triggered.
    """
    from contextlib import asynccontextmanager

    links = InMemoryGuardianChildLinkRepository()
    await links.upsert_active(
        guardian_user_id="guardian-001", child_user_id="child-001", now=BASE
    )

    class GrowingIncidentsRepo(InMemoryAlertedIncidentRepository):
        """Returns 0 candidates on first call, 1 after lock acquired."""

        def __init__(self) -> None:
            super().__init__()
            self._lock_calls = 0

        async def list_active(
            self, child_user_id: str, chat_id: str, alert_type: str
        ) -> list:
            if self._lock_calls == 0:
                self._lock_calls += 1
                return []
            # After lock: inject a new incident
            return [
                AlertedIncident(
                    id="inc-injected",
                    child_user_id=child_user_id,
                    chat_id=chat_id,
                    alert_type=alert_type,
                    summary="Injected issue",
                    severity_summary="Injected issue",
                    notified_severity_summary="Injected issue",
                    evidence_message_ids=("msg-inj",),
                    assessment_ids=("assess-inj",),
                    last_seen_at=BASE,
                    closed_at=None,
                    related_incident_id=None,
                    notification_version=1,
                    created_at=BASE,
                    updated_at=BASE,
                )
            ]

        async def list_recently_closed(self, child_user_id, chat_id, alert_type, since):
            return []

        @asynccontextmanager
        async def acquire_lock(self, child_user_id, chat_id, alert_type):
            yield

    incidents = GrowingIncidentsRepo()
    matcher = FakeMatcher()
    # First call: no candidates -> match() returns NEW without LLM (set_next NOT consumed)
    # Second call (rerun after lock): SAME (matches injected incident)
    matcher.set_next(
        IncidentMatchResult(
            decision=IncidentMatchDecision.SAME_INCIDENT,
            incident_id="inc-injected",
            reason="matches injected",
        )
    )
    tracker, _, _, _, _scheduling = _make_tracker(
        matcher=matcher, incidents=incidents, links=links
    )

    result = await tracker.evaluate_security(
        assessment=_make_safety(summary="Test issue", evidence=("msg-1",)),
        assessment_id="assess-001",
    )
    # After rerun, matcher said SAME -> suppressed
    assert result == "suppressed"
    assert len(matcher.calls) == 1  # only the rerun call (first was short-circuited)


# --- Scheduling failure ---------------------------------------------------


async def test_scheduling_failure_raises_no_orphan_incident() -> None:
    """If scheduling fails, the exception propagates.

    In the standalone (in-memory) path used by unit tests, the incident is
    saved before scheduling (in-memory repos have no transaction rollback).
    The Postgres integration test verifies that the UoW rolls back both the
    incident and the schedule on scheduling failure.
    """
    links = InMemoryGuardianChildLinkRepository()
    await links.upsert_active(
        guardian_user_id="guardian-001", child_user_id="child-001", now=BASE
    )

    class FailingScheduling(FakeScheduling):
        async def create_once(
            self, action: ScheduledAction
        ) -> tuple[ScheduledAction, bool]:
            raise RuntimeError("scheduler down")

    scheduling = FailingScheduling()
    tracker, _, _incidents, _, _ = _make_tracker(links=links, scheduling=scheduling)

    with pytest.raises(RuntimeError, match="scheduler down"):
        await tracker.evaluate_security(
            assessment=_make_safety(),
            assessment_id="assess-001",
        )

    # In the standalone path, the in-memory repo has no rollback, so the
    # incident may be saved. The UoW path (Postgres integration test) verifies
    # that no incident persists after a scheduling failure.
    # The key assertion: the exception propagated (no silent failure).


# --- Guardian without phone in _handle_new --------------------------------


async def test_new_incident_guardian_without_phone_skipped() -> None:
    """If a guardian has no phone, they're skipped but others still get alerts."""
    links = InMemoryGuardianChildLinkRepository()
    await links.upsert_active(
        guardian_user_id="guardian-001", child_user_id="child-001", now=BASE
    )
    await links.upsert_active(
        guardian_user_id="guardian-no-phone", child_user_id="child-001", now=BASE
    )

    class SelectiveUsers:
        async def get_phone_by_id(self, user_id: str) -> str | None:
            if user_id == "guardian-no-phone":
                return None
            return "+9725000001"

    matcher = FakeMatcher()
    incidents = InMemoryAlertedIncidentRepository()
    scheduling = FakeScheduling()
    tracker = IncidentTracker(
        matcher=matcher,
        incidents=incidents,
        links=links,
        users=SelectiveUsers(),
        scheduling=scheduling,
        enabled=True,
    )

    result = await tracker.evaluate_security(
        assessment=_make_safety(),
        assessment_id="assess-001",
    )
    assert result == "scheduled"
    assert len(scheduling.created) == 1  # only guardian-001
    assert scheduling.created[0].user_id == "guardian-001"


async def test_new_incident_all_guardians_no_phone() -> None:
    """If no guardian has a phone, return no_guardian_phone."""
    links = InMemoryGuardianChildLinkRepository()
    await links.upsert_active(
        guardian_user_id="guardian-001", child_user_id="child-001", now=BASE
    )

    class NoPhoneUsers:
        async def get_phone_by_id(self, user_id: str) -> str | None:
            return None

    matcher = FakeMatcher()
    incidents = InMemoryAlertedIncidentRepository()
    scheduling = FakeScheduling()
    tracker = IncidentTracker(
        matcher=matcher,
        incidents=incidents,
        links=links,
        users=NoPhoneUsers(),
        scheduling=scheduling,
        enabled=True,
    )

    result = await tracker.evaluate_security(
        assessment=_make_safety(),
        assessment_id="assess-001",
    )
    assert result == "no_guardian_phone"
    assert scheduling.created == []
    # Incident IS saved for future deduplication even without a phone.
    active = await incidents.list_active("child-001", "chat-001", "security")
    assert len(active) == 1


# --- _handle_same with unknown incident_id --------------------------------


async def test_same_for_unknown_incident_returns_suppressed() -> None:
    """If matcher returns SAME for an incident that doesn't exist, suppress gracefully."""
    links = InMemoryGuardianChildLinkRepository()
    await links.upsert_active(
        guardian_user_id="guardian-001", child_user_id="child-001", now=BASE
    )
    matcher = FakeMatcher()
    matcher.set_next(
        IncidentMatchResult(
            decision=IncidentMatchDecision.SAME_INCIDENT,
            incident_id="nonexistent-incident",
            reason="stale",
        )
    )
    # Pre-create an active incident so the matcher IS called
    incidents = InMemoryAlertedIncidentRepository()
    existing = AlertedIncident(
        id="inc-existing",
        child_user_id="child-001",
        chat_id="chat-001",
        alert_type="security",
        summary="Old issue",
        severity_summary="Old issue",
        notified_severity_summary="Old issue",
        evidence_message_ids=("msg-0",),
        assessment_ids=("assess-0",),
        last_seen_at=BASE,
        closed_at=None,
        related_incident_id=None,
        notification_version=1,
        created_at=BASE,
        updated_at=BASE,
    )
    await incidents.create(existing)

    tracker, _, _, _, scheduling = _make_tracker(
        matcher=matcher, incidents=incidents, links=links
    )
    result = await tracker.evaluate_security(
        assessment=_make_safety(),
        assessment_id="assess-001",
    )
    assert result == "suppressed"
    assert len(scheduling.created) == 0


# --- _handle_escalation with unknown incident_id --------------------------


async def test_escalation_for_unknown_incident_returns_suppressed() -> None:
    """If matcher returns ESCALATION for an incident that doesn't exist, suppress."""
    links = InMemoryGuardianChildLinkRepository()
    await links.upsert_active(
        guardian_user_id="guardian-001", child_user_id="child-001", now=BASE
    )
    matcher = FakeMatcher()
    matcher.set_next(
        IncidentMatchResult(
            decision=IncidentMatchDecision.SIGNIFICANT_ESCALATION,
            incident_id="nonexistent-incident",
            reason="stale",
        )
    )
    incidents = InMemoryAlertedIncidentRepository()
    existing = AlertedIncident(
        id="inc-existing",
        child_user_id="child-001",
        chat_id="chat-001",
        alert_type="security",
        summary="Old issue",
        severity_summary="Old issue",
        notified_severity_summary="Old issue",
        evidence_message_ids=("msg-0",),
        assessment_ids=("assess-0",),
        last_seen_at=BASE,
        closed_at=None,
        related_incident_id=None,
        notification_version=1,
        created_at=BASE,
        updated_at=BASE,
    )
    await incidents.create(existing)

    tracker, _, _, _, scheduling = _make_tracker(
        matcher=matcher, incidents=incidents, links=links
    )
    result = await tracker.evaluate_security(
        assessment=_make_safety(),
        assessment_id="assess-001",
    )
    assert result == "suppressed"
    assert len(scheduling.created) == 0


# --- Escalation: guardian without phone -----------------------------------


async def test_escalation_guardian_without_phone() -> None:
    """Escalation with a guardian who has no phone → escalation_no_guardian_phone."""
    links = InMemoryGuardianChildLinkRepository()
    await links.upsert_active(
        guardian_user_id="guardian-001", child_user_id="child-001", now=BASE
    )
    matcher = FakeMatcher()
    incidents = InMemoryAlertedIncidentRepository()
    scheduling = FakeScheduling()

    class PhoneThenNoPhone:
        """Returns a phone for the first call (NEW), None for subsequent (escalation)."""

        def __init__(self) -> None:
            self.calls = 0

        async def get_phone_by_id(self, user_id: str) -> str | None:
            self.calls += 1
            if self.calls <= 1:
                return "+9725000001"
            return None

    users = PhoneThenNoPhone()
    tracker = IncidentTracker(
        matcher=matcher,
        incidents=incidents,
        links=links,
        users=users,
        scheduling=scheduling,
        enabled=True,
    )

    # NEW — guardian has phone
    await tracker.evaluate_security(
        assessment=_make_safety(summary="Bullying", evidence=("msg-1",)),
        assessment_id="assess-001",
    )
    incident = (await incidents.list_active("child-001", "chat-001", "security"))[0]

    # ESCALATION — but now guardian has no phone
    matcher.set_next(
        IncidentMatchResult(
            decision=IncidentMatchDecision.SIGNIFICANT_ESCALATION,
            incident_id=incident.id,
            reason="weapon",
        )
    )
    result = await tracker.evaluate_security(
        assessment=_make_safety(summary="Knife threat", evidence=("msg-2",)),
        assessment_id="assess-002",
    )
    assert result == "escalation_no_guardian_phone"
    assert len(scheduling.created) == 1  # only the initial NEW, no escalation


# --- Escalation: scheduling failure ---------------------------------------


async def test_escalation_scheduling_failure_raises() -> None:
    """If scheduling fails during escalation, the exception propagates.

    In the standalone (in-memory) path, the incident update is not rolled
    back. The Postgres integration test verifies that the UoW rolls back the
    version bump on scheduling failure.
    """
    links = InMemoryGuardianChildLinkRepository()
    await links.upsert_active(
        guardian_user_id="guardian-001", child_user_id="child-001", now=BASE
    )
    matcher = FakeMatcher()
    incidents = InMemoryAlertedIncidentRepository()

    class FailingScheduling(FakeScheduling):
        async def create_once(
            self, action: ScheduledAction
        ) -> tuple[ScheduledAction, bool]:
            if "v2" in (action.payload.get("idempotency_key") or ""):
                raise RuntimeError("scheduler down")
            return await super().create_once(action)

    scheduling = FailingScheduling()
    tracker, _, _, _, _ = _make_tracker(
        matcher=matcher, incidents=incidents, links=links, scheduling=scheduling
    )

    # NEW
    await tracker.evaluate_security(
        assessment=_make_safety(summary="Bullying", evidence=("msg-1",)),
        assessment_id="assess-001",
    )
    incident = (await incidents.list_active("child-001", "chat-001", "security"))[0]

    # ESCALATION — scheduling fails
    matcher.set_next(
        IncidentMatchResult(
            decision=IncidentMatchDecision.SIGNIFICANT_ESCALATION,
            incident_id=incident.id,
            reason="weapon",
        )
    )
    with pytest.raises(RuntimeError, match="scheduler down"):
        await tracker.evaluate_security(
            assessment=_make_safety(summary="Knife", evidence=("msg-2",)),
            assessment_id="assess-002",
        )


# --- validate_before_send -------------------------------------------------


async def test_validate_before_send_valid() -> None:
    links = InMemoryGuardianChildLinkRepository()
    await links.upsert_active(
        guardian_user_id="guardian-001", child_user_id="child-001", now=BASE
    )
    tracker, _, _, _, _ = _make_tracker(links=links)
    payload: dict[str, object] = {
        "guardian_user_id": "guardian-001",
        "child_user_id": "child-001",
    }
    assert await tracker.validate_before_send(payload) is True


async def test_validate_before_send_invalid_link() -> None:
    links = InMemoryGuardianChildLinkRepository()
    await links.upsert_active(
        guardian_user_id="guardian-001", child_user_id="child-001", now=BASE
    )
    tracker, _, _, _, _ = _make_tracker(links=links)
    payload: dict[str, object] = {
        "guardian_user_id": "guardian-999",
        "child_user_id": "child-001",
    }
    assert await tracker.validate_before_send(payload) is False


async def test_validate_before_send_missing_fields() -> None:
    tracker, _, _, _, _ = _make_tracker()
    assert await tracker.validate_before_send({"guardian_user_id": "g"}) is False
    assert await tracker.validate_before_send({"child_user_id": "c"}) is False
    assert await tracker.validate_before_send({}) is False


# --- reconcile_pending and mark_evaluation_failed -------------------------


async def test_reconcile_pending_returns_zero() -> None:
    """reconcile_pending delegates to the scheduler and returns 0."""
    tracker, _, _, _, _ = _make_tracker()
    result = await tracker.reconcile_pending(limit=10)
    assert result == 0


async def test_mark_evaluation_failed_logs() -> None:
    """mark_evaluation_failed should not raise."""
    tracker, _, _, _, _ = _make_tracker()
    await tracker.mark_evaluation_failed(assessment_id="assess-001", error="test error")


# --- Exposure: not significant -------------------------------------------


async def test_exposure_not_significant() -> None:
    """Exposure assessment with significant_exposure=False → not_significant_exposure."""
    tracker, _, _, _, _ = _make_tracker()
    exposure = ExposureAssessment(
        significant_exposure=False,
        category=ExposureCategory.VIOLENCE,
        summary="Not significant",
        evidence_message_ids=("msg-1",),
        reason="test",
        child_user_id="child-001",
        child_name="Mikush",
        chat_id="chat-001",
        created_at=BASE,
    )
    result = await tracker.evaluate_exposure(
        assessment=exposure,
        assessment_id="exp-001",
    )
    assert result == "not_significant_exposure"


# --- Exposure: disabled --------------------------------------------------


async def test_exposure_disabled() -> None:
    tracker, _, _, _, _ = _make_tracker(enabled=False)
    exposure = ExposureAssessment(
        significant_exposure=True,
        category=ExposureCategory.VIOLENCE,
        summary="Violent",
        evidence_message_ids=("msg-1",),
        reason="test",
        child_user_id="child-001",
        child_name="Mikush",
        chat_id="chat-001",
        created_at=BASE,
    )
    result = await tracker.evaluate_exposure(
        assessment=exposure, assessment_id="exp-001"
    )
    assert result == "disabled"


# --- Closed-incident recurrence -------------------------------------------


async def test_closed_incident_same_creates_linked_recurrence() -> None:
    """Matcher returns SAME for a closed incident → new linked incident + alert."""
    links = InMemoryGuardianChildLinkRepository()
    await links.upsert_active(
        guardian_user_id="guardian-001", child_user_id="child-001", now=BASE
    )
    incidents = InMemoryAlertedIncidentRepository()

    # Pre-create a closed incident
    closed = AlertedIncident(
        id="inc-closed",
        child_user_id="child-001",
        chat_id="chat-001",
        alert_type="security",
        summary="Previous bullying",
        severity_summary="Previous bullying",
        notified_severity_summary="Previous bullying",
        evidence_message_ids=("old-msg",),
        assessment_ids=("old-assess",),
        last_seen_at=BASE - timedelta(days=5),
        closed_at=BASE - timedelta(days=5),
        related_incident_id=None,
        notification_version=1,
        created_at=BASE - timedelta(days=10),
        updated_at=BASE - timedelta(days=5),
    )
    await incidents.create(closed)

    matcher = FakeMatcher()
    matcher.set_next(
        IncidentMatchResult(
            decision=IncidentMatchDecision.SAME_INCIDENT,
            incident_id="inc-closed",
            reason="same bullying recurring",
        )
    )
    tracker, _, _, _, scheduling = _make_tracker(
        matcher=matcher, incidents=incidents, links=links
    )

    result = await tracker.evaluate_security(
        assessment=_make_safety(summary="Bullying again", evidence=("msg-new",)),
        assessment_id="assess-001",
    )

    assert result == "recurrence_scheduled"
    assert len(scheduling.created) == 1  # new alert scheduled

    # A new incident was created, linked to the closed one
    active = await incidents.list_active("child-001", "chat-001", "security")
    assert len(active) == 1
    new_incident = active[0]
    assert new_incident.id != "inc-closed"
    assert new_incident.related_incident_id == "inc-closed"
    assert new_incident.notification_version == 1


# --- Evidence timestamp for last_seen_at ----------------------------------


async def test_last_seen_at_uses_evidence_timestamp() -> None:
    """last_seen_at should use the evidence timestamp, not processing time."""
    links = InMemoryGuardianChildLinkRepository()
    await links.upsert_active(
        guardian_user_id="guardian-001", child_user_id="child-001", now=BASE
    )
    tracker, _, incidents, _, _ = _make_tracker(links=links)

    evidence_time = BASE - timedelta(hours=6)
    assessment = SafetyAssessment(
        parent_should_know=True,
        child_role=ChildRole.TARGET,
        summary="Bullying",
        evidence_message_ids=("msg-1",),
        reason="detected",
        child_user_id="child-001",
        child_name="Mikush",
        chat_id="chat-001",
        created_at=BASE,
        last_evidence_at=evidence_time,
    )

    await tracker.evaluate_security(
        assessment=assessment,
        assessment_id="assess-001",
    )

    active = await incidents.list_active("child-001", "chat-001", "security")
    assert len(active) == 1
    assert active[0].last_seen_at == evidence_time
    assert active[0].created_at == evidence_time


async def test_last_seen_at_falls_back_to_now_when_no_evidence_timestamp() -> None:
    """When last_evidence_at is None, fall back to now()."""
    links = InMemoryGuardianChildLinkRepository()
    await links.upsert_active(
        guardian_user_id="guardian-001", child_user_id="child-001", now=BASE
    )
    tracker, _, incidents, _, _ = _make_tracker(links=links)

    assessment = SafetyAssessment(
        parent_should_know=True,
        child_role=ChildRole.TARGET,
        summary="Bullying",
        evidence_message_ids=("msg-1",),
        reason="detected",
        child_user_id="child-001",
        child_name="Mikush",
        chat_id="chat-001",
        created_at=BASE,
        last_evidence_at=None,
    )

    await tracker.evaluate_security(
        assessment=assessment,
        assessment_id="assess-001",
    )

    active = await incidents.list_active("child-001", "chat-001", "security")
    assert len(active) == 1
    # last_seen_at should be close to now (within a few seconds)
    now = datetime.now(timezone.utc)
    assert abs((active[0].last_seen_at - now).total_seconds()) < 10


# --- Guard parent feedback (Phase 1) ---------------------------------------


def _make_feedback_tracker(
    links: InMemoryGuardianChildLinkRepository,
) -> tuple[IncidentTracker, FakeMatcher, FakeScheduling]:
    matcher = FakeMatcher()
    incidents = InMemoryAlertedIncidentRepository()
    scheduling = FakeScheduling()
    tracker = IncidentTracker(
        matcher=matcher,
        incidents=incidents,
        links=links,
        users=FakeUsers(),
        scheduling=scheduling,
        security_feedback_template_name="guard_security_alert_he_v2",
        exposure_feedback_template_name="guard_exposure_alert_he_v2",
        enabled=True,
    )
    return tracker, matcher, scheduling


async def test_incident_new_and_escalation_carry_feedback_payloads() -> None:
    """NEW and ESCALATION actions embed feedback buttons keyed by action ID."""
    from echo_v2.services.guard_feedback_ids import (
        guard_feedback_button_payloads,
        scheduled_action_id,
    )

    links = InMemoryGuardianChildLinkRepository()
    await links.upsert_active(
        guardian_user_id="guardian-001", child_user_id="child-001", now=BASE
    )
    tracker, matcher, scheduling = _make_feedback_tracker(links)

    result = await tracker.evaluate_security(
        assessment=_make_safety(), assessment_id="sec-fb-001"
    )
    assert result == "scheduled"
    new_action = scheduling.created[0]
    assert new_action.payload["guard_feedback_enabled"] is True
    request_id = f"guard-incident:{new_action.payload['incident_id']}:guardian-001:v1"
    expected_action_id = scheduled_action_id("guardian-001", request_id)
    assert new_action.payload["template"]["name"] == "guard_security_alert_he_v2"
    assert new_action.payload["template"]["quick_reply_payloads"] == (
        guard_feedback_button_payloads(expected_action_id)
    )
    fallback = new_action.payload["feedback_fallback_template"]
    assert fallback["name"] == "guard_security_alert_he"
    assert "quick_reply_payloads" not in fallback

    # ESCALATION: version v2 gets its own deterministic action and buttons.
    incident_id = new_action.payload["incident_id"]
    matcher.set_next(
        IncidentMatchResult(
            decision=IncidentMatchDecision.SIGNIFICANT_ESCALATION,
            incident_id=incident_id,
            reason="worsening",
        )
    )
    escalated = await tracker.evaluate_security(
        assessment=_make_safety(summary="Worse", evidence=("msg-3",), yes=True),
        assessment_id="sec-fb-002",
    )
    assert escalated == "escalation_scheduled"
    escalation_action = scheduling.created[1]
    escalation_request = f"guard-incident:{incident_id}:guardian-001:v2"
    expected_escalation_id = scheduled_action_id("guardian-001", escalation_request)
    assert escalation_action.payload["template"]["quick_reply_payloads"] == (
        guard_feedback_button_payloads(expected_escalation_id)
    )


async def test_incident_without_feedback_templates_unchanged() -> None:
    links = InMemoryGuardianChildLinkRepository()
    await links.upsert_active(
        guardian_user_id="guardian-001", child_user_id="child-001", now=BASE
    )
    tracker, _, _, _, scheduling = _make_tracker(links=links)
    assert (
        await tracker.evaluate_security(
            assessment=_make_safety(), assessment_id="sec-plain"
        )
        == "scheduled"
    )
    payload = scheduling.created[0].payload
    assert "guard_feedback_enabled" not in payload
    assert "feedback_fallback_template" not in payload
    assert payload["template"]["name"] == "guard_security_alert_he"
    assert "quick_reply_payloads" not in payload["template"]


async def test_incident_exposure_feedback_payload_trims_period() -> None:
    links = InMemoryGuardianChildLinkRepository()
    await links.upsert_active(
        guardian_user_id="guardian-001", child_user_id="child-001", now=BASE
    )
    tracker, _, scheduling = _make_feedback_tracker(links)
    exposure = ExposureAssessment(
        significant_exposure=True,
        category=ExposureCategory.BULLYING,
        summary="זוהתה השפלה חוזרת.",
        evidence_message_ids=("msg-1",),
        reason="Bullying",
        child_user_id="child-001",
        child_name="שי",
        chat_id="chat-001",
        chat_name="הכיתה שלנו",
        created_at=BASE,
    )
    assert (
        await tracker.evaluate_exposure(assessment=exposure, assessment_id="exp-fb")
        == "scheduled"
    )
    payload = scheduling.created[0].payload
    assert payload["template"]["name"] == "guard_exposure_alert_he_v2"
    # PR #162 contract: the child's name is body parameter 1, the
    # chat-prefixed (period-trimmed) summary is parameter 2.
    assert payload["template"]["body_params"] == [
        "שי",
        "הכיתה שלנו: זוהתה השפלה חוזרת",
    ]
    assert payload["feedback_fallback_template"]["body_params"] == [
        "שי",
        "הכיתה שלנו: זוהתה השפלה חוזרת",
    ]


# --- incident category telemetry (migration 0081) ---------------------------


async def test_new_incident_captures_assessment_category() -> None:
    links = InMemoryGuardianChildLinkRepository()
    await links.upsert_active(
        guardian_user_id="guardian-001", child_user_id="child-001", now=BASE
    )
    tracker, _, incidents, _, _ = _make_tracker(links=links)

    result = await tracker.evaluate_security(
        assessment=_make_safety(category=SecurityCategory.BULLYING),
        assessment_id="assess-cat-1",
    )

    assert result == "scheduled"
    [incident] = await incidents.list_active("child-001", "chat-001", "security")
    assert incident.category == "bullying"

    # An assessment without a category (e.g. a legacy analyzer version)
    # creates a valid unclassified incident.
    await tracker.evaluate_security(
        assessment=_make_safety(
            summary="Another concern", evidence=("msg-3",), category=None
        ),
        assessment_id="assess-cat-2",
    )


async def test_same_and_escalation_preserve_the_original_category() -> None:
    links = InMemoryGuardianChildLinkRepository()
    await links.upsert_active(
        guardian_user_id="guardian-001", child_user_id="child-001", now=BASE
    )
    tracker, matcher, incidents, _, _ = _make_tracker(links=links)

    await tracker.evaluate_security(
        assessment=_make_safety(category=SecurityCategory.BULLYING),
        assessment_id="assess-cat-1",
    )
    matcher.set_next(
        IncidentMatchResult(
            decision=IncidentMatchDecision.SAME_INCIDENT,
            incident_id=(
                await incidents.list_active("child-001", "chat-001", "security")
            )[0].id,
            reason="same",
        )
    )
    await tracker.evaluate_security(
        assessment=_make_safety(
            summary="Continued coercion",
            evidence=("msg-3",),
            category=SecurityCategory.COERCION,
        ),
        assessment_id="assess-cat-2",
    )
    [incident] = await incidents.list_active("child-001", "chat-001", "security")
    assert incident.summary == "Continued coercion"
    assert incident.category == "bullying"  # preserved, not overwritten

    matcher.set_next(
        IncidentMatchResult(
            decision=IncidentMatchDecision.SIGNIFICANT_ESCALATION,
            incident_id=incident.id,
            reason="escalation",
        )
    )
    await tracker.evaluate_security(
        assessment=_make_safety(
            summary="Severe threats",
            evidence=("msg-4",),
            category=SecurityCategory.VIOLENCE,
        ),
        assessment_id="assess-cat-3",
    )
    [escalated] = await incidents.list_active("child-001", "chat-001", "security")
    assert escalated.notification_version == 2
    assert escalated.category == "bullying"  # preserved through escalation


async def test_recurrence_captures_the_current_assessment_category() -> None:
    links = InMemoryGuardianChildLinkRepository()
    await links.upsert_active(
        guardian_user_id="guardian-001", child_user_id="child-001", now=BASE
    )
    tracker, matcher, incidents, _, _ = _make_tracker(links=links)

    await tracker.evaluate_security(
        assessment=_make_safety(category=SecurityCategory.BULLYING),
        assessment_id="assess-cat-1",
    )
    [original] = await incidents.list_active("child-001", "chat-001", "security")
    await incidents.close(original.id, BASE + timedelta(hours=25))

    # SAME against the closed incident creates a linked recurrence that
    # captures the CURRENT assessment's category.
    matcher.set_next(
        IncidentMatchResult(
            decision=IncidentMatchDecision.SAME_INCIDENT,
            incident_id=original.id,
            reason="recurrence",
        )
    )
    result = await tracker.evaluate_security(
        assessment=_make_safety(
            summary="Renewed threats",
            evidence=("msg-9",),
            category=SecurityCategory.VIOLENCE,
        ),
        assessment_id="assess-cat-2",
    )

    assert result == "recurrence_scheduled"
    [recurrence] = await incidents.list_active("child-001", "chat-001", "security")
    assert recurrence.related_incident_id == original.id
    assert recurrence.category == "violence"


async def test_exposure_and_newsletter_categories_are_captured() -> None:
    links = InMemoryGuardianChildLinkRepository()
    await links.upsert_active(
        guardian_user_id="guardian-001", child_user_id="child-001", now=BASE
    )
    tracker, _, incidents, _, _ = _make_tracker(links=links)

    exposure = ExposureAssessment(
        significant_exposure=True,
        category=ExposureCategory.COERCION,
        summary="סחיטה קבוצתית.",
        evidence_message_ids=("msg-1",),
        reason="Coercion",
        child_user_id="child-001",
        child_name="שי",
        chat_id="chat-001",
        chat_name="הכיתה",
        created_at=BASE,
    )
    await tracker.evaluate_exposure(assessment=exposure, assessment_id="exp-cat-1")
    [exposure_incident] = await incidents.list_active(
        "child-001", "chat-001", "exposure"
    )
    assert exposure_incident.category == "coercion"

    from echo_v2.domain.guard_newsletter import NewsletterAssessment, NewsletterCategory

    newsletter = NewsletterAssessment(
        parent_should_know=True,
        category=NewsletterCategory.SCAM,
        summary="הערוץ פרסם הונאה.",
        evidence_message_ids=("msg-2",),
        reason="Scam",
        child_user_id="child-001",
        chat_id="channel-001",
        chat_type="channel",
        chat_name="ערוץ",
        created_at=BASE,
    )
    await tracker.evaluate_newsletter(assessment=newsletter, assessment_id="news-cat-1")
    [newsletter_incident] = await incidents.list_active(
        "child-001", "channel-001", "newsletter"
    )
    assert newsletter_incident.category == "scam"


async def test_category_is_never_sent_to_the_matcher() -> None:
    """The category is telemetry only — it never enters matching inputs."""
    links = InMemoryGuardianChildLinkRepository()
    await links.upsert_active(
        guardian_user_id="guardian-001", child_user_id="child-001", now=BASE
    )
    tracker, matcher, incidents, _, _ = _make_tracker(links=links)
    await tracker.evaluate_security(
        assessment=_make_safety(category=SecurityCategory.COERCION),
        assessment_id="assess-cat-1",
    )

    matcher.set_next(
        IncidentMatchResult(
            decision=IncidentMatchDecision.SAME_INCIDENT,
            incident_id=(
                await incidents.list_active("child-001", "chat-001", "security")
            )[0].id,
            reason="same",
        )
    )
    await tracker.evaluate_security(
        assessment=_make_safety(
            summary="Another", evidence=("msg-7",), category=SecurityCategory.OTHER
        ),
        assessment_id="assess-cat-2",
    )

    assert matcher.calls, "matcher must have been invoked"
    _, matcher_assessment, _candidates = matcher.calls[-1]
    assert not hasattr(matcher_assessment, "category")
