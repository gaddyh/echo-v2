"""Newsletter (channel content) incident lifecycle tests."""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from echo_v2.domain.alerted_incident import AlertedIncident
from echo_v2.domain.guard_newsletter import NewsletterAssessment
from echo_v2.persistence.alerted_incident_repository import (
    InMemoryAlertedIncidentRepository,
)
from echo_v2.persistence.guard_repositories import InMemoryGuardianChildLinkRepository
from echo_v2.services.incident_matcher import (
    IncidentMatchDecision,
    IncidentMatchResult,
)
from echo_v2.services.incident_tracker import IncidentTracker
from tests.services.test_incident_tracker import (
    BASE,
    FakeMatcher,
    FakeScheduling,
    FakeUsers,
)

pytestmark = pytest.mark.asyncio


def _make_newsletter(
    *,
    summary: str = "הערוץ פרסם קישור לערוץ תוכן למבוגרים בלבד",
    evidence: tuple[str, ...] = ("msg-1",),
    child_id: str = "child-001",
    chat_id: str = "channel@newsletter",
    chat_name: str = "ערוץ הכדורגל",
    child_name: str = "Mikush",
    yes: bool | None = True,
    created_at: datetime | None = BASE,
) -> NewsletterAssessment:
    return NewsletterAssessment(
        parent_should_know=yes,
        summary=summary,
        evidence_message_ids=evidence,
        reason="The channel published content warranting parental attention.",
        child_user_id=child_id,
        child_name=child_name,
        chat_id=chat_id,
        chat_type="channel",
        chat_name=chat_name,
        created_at=created_at,
    )


async def _make_tracker(
    *,
    matcher: FakeMatcher | None = None,
    incidents: InMemoryAlertedIncidentRepository | None = None,
    scheduling: FakeScheduling | None = None,
) -> tuple[
    IncidentTracker,
    FakeMatcher,
    InMemoryAlertedIncidentRepository,
    FakeScheduling,
]:
    matcher = matcher or FakeMatcher()
    incidents = incidents or InMemoryAlertedIncidentRepository()
    links = InMemoryGuardianChildLinkRepository()
    await links.upsert_active(
        guardian_user_id="guardian-001", child_user_id="child-001", now=BASE
    )
    scheduling = scheduling or FakeScheduling()
    tracker = IncidentTracker(
        matcher=matcher,
        incidents=incidents,
        links=links,
        users=FakeUsers(),
        scheduling=scheduling,
        enabled=True,
    )
    return tracker, matcher, incidents, scheduling


async def test_newsletter_positive_creates_incident_and_alert() -> None:
    tracker, matcher, incidents, scheduling = await _make_tracker()
    result = await tracker.evaluate_newsletter(
        assessment=_make_newsletter(), assessment_id="assessment-1"
    )
    assert result == "scheduled"
    # No prior candidates: NEW without an LLM matcher call.
    assert not matcher.calls
    active = await incidents.list_active(
        "child-001", "channel@newsletter", "newsletter"
    )
    assert len(active) == 1
    incident = active[0]
    assert incident.alert_type == "newsletter"
    assert incident.summary == "הערוץ פרסם קישור לערוץ תוכן למבוגרים בלבד"
    # One scheduled alert per active guardian.
    assert len(scheduling.created) == 1
    action = scheduling.created[0]
    payload = action.payload
    assert payload["kind"] == "guard_newsletter_alert"
    template = payload["template"]
    assert template["name"] == "guard_newsletter_alert_he"
    # The channel name prefixes the analyzer summary (exposure pattern),
    # and the child name is the first body param for the parent greeting.
    assert template["body_params"][0] == "Mikush"
    assert template["body_params"][1].startswith("ערוץ הכדורגל:")
    assert template["body_params"][1].endswith(
        "הערוץ פרסם קישור לערוץ תוכן למבוגרים בלבד"
    )


async def test_newsletter_negative_skips_tracker() -> None:
    tracker, matcher, incidents, _ = await _make_tracker()
    result = await tracker.evaluate_newsletter(
        assessment=_make_newsletter(yes=False), assessment_id="assessment-2"
    )
    assert result == "not_parent_attention"
    assert not matcher.calls
    assert not (
        await incidents.list_active("child-001", "channel@newsletter", "newsletter")
    )


async def test_newsletter_same_incident_suppresses_second_alert() -> None:
    tracker, matcher, _, scheduling = await _make_tracker()
    await tracker.evaluate_newsletter(
        assessment=_make_newsletter(), assessment_id="assessment-1"
    )
    assert len(scheduling.created) == 1
    matcher.set_next(
        IncidentMatchResult(
            decision=IncidentMatchDecision.SAME_INCIDENT,
            incident_id=(await _first_incident_id(tracker)),
            reason="same channel content pattern",
        )
    )
    result = await tracker.evaluate_newsletter(
        assessment=_make_newsletter(
            summary="הערוץ פרסם שוב קישור לערוץ 18+",
            evidence=("msg-9",),
        ),
        assessment_id="assessment-2",
    )
    assert result == "suppressed"
    assert len(scheduling.created) == 1, "SAME never re-alerts"


async def test_newsletter_escalation_bumps_version_and_alerts() -> None:
    tracker, matcher, _, scheduling = await _make_tracker()
    await tracker.evaluate_newsletter(
        assessment=_make_newsletter(), assessment_id="assessment-1"
    )
    incident_id = await _first_incident_id(tracker)
    matcher.set_next(
        IncidentMatchResult(
            decision=IncidentMatchDecision.SIGNIFICANT_ESCALATION,
            incident_id=incident_id,
            reason="worse content",
        )
    )
    result = await tracker.evaluate_newsletter(
        assessment=_make_newsletter(
            summary="הערוץ מפיץ תוכן אלים במיוחד",
            evidence=("msg-5",),
        ),
        assessment_id="assessment-2",
    )
    assert result == "escalation_scheduled"
    assert len(scheduling.created) == 2
    # The stored incident carries the escalated severity summary.
    tracker_incidents = await _all_incidents(tracker)
    assert any(i.notification_version == 2 for i in tracker_incidents), (
        "escalation bumps notification_version"
    )


async def test_newsletter_idempotent_by_assessment() -> None:
    tracker, _, _, scheduling = await _make_tracker()
    first = await tracker.evaluate_newsletter(
        assessment=_make_newsletter(), assessment_id="assessment-1"
    )
    second = await tracker.evaluate_newsletter(
        assessment=_make_newsletter(), assessment_id="assessment-1"
    )
    assert first == "scheduled"
    assert second == "already_processed"
    assert len(scheduling.created) == 1


async def test_newsletter_recurrence_after_auto_close() -> None:
    tracker, matcher, incidents, scheduling = await _make_tracker()
    await tracker.evaluate_newsletter(
        assessment=_make_newsletter(), assessment_id="assessment-1"
    )
    # Auto-close the active incident (24h lifecycle, per amendment 1).
    active = await incidents.list_active(
        "child-001", "channel@newsletter", "newsletter"
    )
    assert len(active) == 1
    closed_id = active[0].id
    await incidents.close(
        closed_id, (active[0].last_seen_at or BASE) + timedelta(hours=25)
    )
    matcher.set_next(
        IncidentMatchResult(
            decision=IncidentMatchDecision.SAME_INCIDENT,
            incident_id=closed_id,
            reason="same channel resumed the same content pattern",
        )
    )
    result = await tracker.evaluate_newsletter(
        assessment=_make_newsletter(
            summary="הערוץ חזר לפרסם תוכן למבוגרים",
            evidence=("msg-7",),
            created_at=BASE + timedelta(hours=30),
        ),
        assessment_id="assessment-3",
    )
    assert result == "recurrence_scheduled"
    assert len(scheduling.created) == 2
    all_incidents = await _all_incidents(tracker)
    assert any(i.related_incident_id is not None for i in all_incidents), (
        "recurrence links to the closed incident"
    )


async def _first_incident_id(tracker: IncidentTracker) -> str:
    incidents = await _all_incidents(tracker)
    assert incidents
    return str(incidents[0].id)


async def _all_incidents(tracker: IncidentTracker) -> list[AlertedIncident]:
    repository = tracker._incidents
    assert isinstance(repository, InMemoryAlertedIncidentRepository)
    return list(repository._incidents.values())
