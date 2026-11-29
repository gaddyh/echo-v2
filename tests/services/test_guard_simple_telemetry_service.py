from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from echo_v2.domain.alerted_incident import AlertedIncident
from echo_v2.domain.chat import Message
from echo_v2.domain.guard_exposure import ExposureAssessment, ExposureCategory
from echo_v2.domain.guard_simple import ChildRole, SafetyAssessment
from echo_v2.domain.parent_attention import (
    ParentAttentionDeliveryOutcome,
    ParentAttentionOutcomeStatus,
)
from echo_v2.domain.scheduling import (
    ScheduledAction,
    ScheduledActionStatus,
    ScheduledActionType,
)
from echo_v2.persistence.alerted_incident_repository import (
    InMemoryAlertedIncidentRepository,
)
from echo_v2.persistence.chat_repositories import InMemoryMessageRepository
from echo_v2.persistence.guard_exposure_repositories import (
    InMemoryGuardExposureAssessmentRepository,
)
from echo_v2.persistence.guard_repositories import (
    InMemoryGuardChatStateRepository,
    InMemoryGuardianChildLinkRepository,
)
from echo_v2.persistence.guard_simple_repositories import (
    InMemoryGuardSimpleAssessmentRepository,
)
from echo_v2.persistence.parent_attention_delivery import (
    InMemoryParentAttentionDeliveryOutcomeRepository,
)
from echo_v2.persistence.scheduled_actions import InMemoryScheduledActionRepository
from echo_v2.persistence.waiting_list_tokens import InMemoryWaitingListSessionRepository
from echo_v2.ports.whatsapp import MessageDirection
from echo_v2.services.guard_simple_telemetry_service import (
    GuardSimpleTelemetryService,
    _decision,
    _decode_cursor,
    _delivery_view,
    _encode_cursor,
    _message_hash,
    _queue_view,
    _uncertainty_view,
)
from echo_v2.services.waiting_list_token_service import WaitingListTokenService

pytestmark = pytest.mark.asyncio
NOW = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)


class FakeUsers:
    async def get_user_info_by_id(self, user_id: str):
        return "+972501234567", "Shay"


def message(message_id: str, text: str) -> Message:
    return Message(
        id=message_id,
        user_id="child",
        connection_id="connection",
        chat_id="class@g.us",
        provider_message_id=f"provider-{message_id}",
        direction=MessageDirection.INBOUND,
        sender_id="sender",
        sender_name="Daniel",
        timestamp=NOW,
        text=text,
    )


def assessment(
    assessment_id: str,
    *,
    decision: bool | None,
    created_at: datetime = NOW,
    input_ids: tuple[str, ...] = (),
    input_hash: str | None = None,
) -> SafetyAssessment:
    return SafetyAssessment(
        id=assessment_id,
        parent_should_know=decision,
        child_role=ChildRole.TARGET if decision is True else ChildRole.UNKNOWN,
        summary="Repeated humiliation."
        if decision is True
        else "Ordinary conversation.",
        reason="Repeated humiliation despite requests to stop.",
        evidence_message_ids=input_ids[:1] if decision is True else (),
        input_message_ids=input_ids,
        input_content_hash=input_hash,
        child_user_id="child",
        child_name="Shay",
        connection_id="connection",
        chat_id="class@g.us",
        chat_type="group",
        chat_name="Class group",
        timezone="UTC",
        window_start=created_at - timedelta(hours=1),
        window_end=created_at,
        created_at=created_at,
    )


async def setup():
    sessions = InMemoryWaitingListSessionRepository()
    tokens = WaitingListTokenService(sessions)
    session_id, _ = await tokens.issue(user_id="guardian")
    links = InMemoryGuardianChildLinkRepository()
    await links.upsert_active(
        guardian_user_id="guardian", child_user_id="child", now=NOW
    )
    states = InMemoryGuardChatStateRepository()
    await states.upsert_on_message(
        child_user_id="child",
        chat_id="class@g.us",
        observed_at=NOW,
        next_analysis_at=NOW + timedelta(minutes=1),
        pending_since=NOW,
        chat_name="Class group",
        is_group=True,
    )
    assessments = InMemoryGuardSimpleAssessmentRepository()
    messages = InMemoryMessageRepository()
    first = message("m1", "Repeated mocking")
    second = message("m2", "Please stop")
    await messages.save(first)
    await messages.save(second)
    exact_hash = _message_hash([first, second])
    await assessments.save(
        assessment("a1", decision=True, input_ids=("m1", "m2"), input_hash=exact_hash)
    )
    await assessments.save(
        assessment("a2", decision=False, created_at=NOW - timedelta(hours=2))
    )
    await assessments.save(
        assessment("a3", decision=None, created_at=NOW - timedelta(hours=3))
    )
    outcomes = InMemoryParentAttentionDeliveryOutcomeRepository()
    await outcomes.save(
        ParentAttentionDeliveryOutcome(
            assessment_id="a1",
            child_user_id="child",
            chat_id="class@g.us",
            status=ParentAttentionOutcomeStatus.SENT,
            reason="provider_confirmed",
            sent_at=NOW,
        )
    )
    service = GuardSimpleTelemetryService(
        token_service=tokens,
        links=links,
        users=FakeUsers(),
        chat_states=states,
        assessments=assessments,
        outcomes=outcomes,
        actions=InMemoryScheduledActionRepository(),
        messages=messages,
    )
    return service, session_id, messages


async def test_activity_lists_recent_rows_and_confirmed_counter() -> None:
    service, session_id, _ = await setup()

    response = await service.list_activity(session_id=session_id)

    assert response is not None
    assert response.summary == {
        "analyzed": 3,
        "yes": 1,
        "no": 1,
        "unknown": 1,
        "notifications": 1,
    }
    assert [row["id"] for row in response.analyses] == ["a1", "a2", "a3"]
    assert response.analyses[0]["delivery"]["label"] == "Sent"
    assert response.analyses[0]["uncertainty"] is None
    assert response.analyses[1]["delivery"]["label"] == "Unknown (historical)"
    assert response.analyses[2]["uncertainty"] == {
        "kind": "empty_context",
        "label": "Operational · empty context",
    }


async def test_activity_merges_exposure_without_message_content() -> None:
    service, session_id, _ = await setup()
    exposure = InMemoryGuardExposureAssessmentRepository()
    await exposure.save(
        ExposureAssessment(
            id="e1",
            significant_exposure=True,
            category=ExposureCategory.BULLYING,
            summary="Repeated targeting.",
            evidence_message_ids=("m1",),
            reason="Targeted humiliation.",
            input_message_ids=("m1",),
            child_user_id="child",
            connection_id="connection",
            chat_id="class@g.us",
            chat_type="group",
            chat_name="Class group",
            timezone="UTC",
            window_start=NOW - timedelta(hours=1),
            window_end=NOW,
            created_at=NOW + timedelta(minutes=1),
        )
    )
    service._exposure_assessments = exposure

    response = await service.list_activity(session_id=session_id, analyzer="exposure")
    assert response is not None
    assert response.summary["yes"] == 1
    assert response.analyses[0]["analyzer"] == "exposure"
    detail = await service.get_analysis(session_id=session_id, assessment_id="e1")
    assert detail is not None
    assert detail["evidence_messages"] == []
    context = await service.get_context(session_id=session_id, assessment_id="e1")
    assert context is not None and context["messages"] == []


async def test_activity_chat_name_filter_spans_analyzers_and_paginates() -> None:
    service, session_id, _ = await setup()
    await service._assessments.save(
        replace(
            assessment("other", decision=True, created_at=NOW + timedelta(minutes=2)),
            chat_id="other@g.us",
            chat_name="Other group",
        )
    )
    exposure = InMemoryGuardExposureAssessmentRepository()
    matching = ExposureAssessment(
        id="matching-exposure",
        significant_exposure=True,
        category=ExposureCategory.BULLYING,
        summary="Repeated targeting.",
        evidence_message_ids=(),
        reason="Targeted humiliation.",
        input_message_ids=(),
        child_user_id="child",
        connection_id="connection",
        chat_id="class@g.us",
        chat_type="group",
        chat_name="Class group",
        timezone="UTC",
        window_start=NOW,
        window_end=NOW,
        created_at=NOW + timedelta(minutes=3),
    )
    await exposure.save(matching)
    await exposure.save(
        replace(
            matching, id="other-exposure", chat_id="other@g.us", chat_name="Other group"
        )
    )
    service._exposure_assessments = exposure

    first = await service.list_activity(
        session_id=session_id,
        chat_name="  cLaSs  ",
        limit=2,
        date_from=NOW - timedelta(hours=4),
        date_to=NOW + timedelta(minutes=4),
    )
    assert first is not None
    assert len(first.analyses) == 2
    assert first.summary["analyzed"] == 4
    assert first.next_cursor is not None
    assert [row["chat_name"] for row in first.analyses] == [
        "Class group",
        "Class group",
    ]

    second = await service.list_activity(
        session_id=session_id,
        chat_name="class",
        limit=2,
        cursor=first.next_cursor,
        date_from=NOW - timedelta(hours=4),
        date_to=NOW + timedelta(minutes=4),
    )
    assert second is not None
    assert len(second.analyses) == 2
    assert second.next_cursor is None
    assert all("class" in row["chat_name"].casefold() for row in second.analyses)


async def test_activity_filters_and_cursor_are_scoped_to_linked_children() -> None:
    service, session_id, _ = await setup()

    response = await service.list_activity(
        session_id=session_id,
        decision="uncertain",
        limit=1,
    )

    assert response is not None
    assert response.summary["unknown"] == 1
    assert len(response.analyses) == 1
    assert response.next_cursor is None
    unauthorized = await service.list_activity(
        session_id=session_id, child_user_id="other"
    )
    assert unauthorized is not None and unauthorized.analyses == ()


async def test_activity_keeps_all_child_options_when_one_child_is_selected() -> None:
    service, session_id, _ = await setup()
    await service._links.upsert_active(
        guardian_user_id="guardian", child_user_id="child-2", now=NOW
    )
    second = replace(
        assessment("a2", decision=False),
        child_user_id="child-2",
        child_name="Noa",
    )
    await service._assessments.save(second)

    selected = await service.list_activity(session_id=session_id, child_user_id="child")
    switched = await service.list_activity(
        session_id=session_id, child_user_id="child-2"
    )

    assert selected is not None and switched is not None
    assert [child["id"] for child in selected.children] == ["child", "child-2"]
    assert [child["id"] for child in switched.children] == ["child", "child-2"]
    assert {row["child_user_id"] for row in selected.analyses} == {"child"}
    assert {row["child_user_id"] for row in switched.analyses} == {"child-2"}


async def test_detail_and_context_report_exact_verified_content() -> None:
    service, session_id, _ = await setup()

    uncertain_detail = await service.get_analysis(
        session_id=session_id, assessment_id="a3"
    )
    assert uncertain_detail is not None
    assert uncertain_detail["uncertainty"] == {
        "kind": "empty_context",
        "label": "Operational · empty context",
    }

    detail = await service.get_analysis(session_id=session_id, assessment_id="a1")
    context = await service.get_context(session_id=session_id, assessment_id="a1")

    assert detail is not None and detail["decision"] == "yes"
    assert detail["evidence_messages"][0]["cited"] is True
    assert context is not None
    assert context["trust"] == "exact message selection, verified content"
    assert [item["id"] for item in context["messages"]] == ["m1", "m2"]


async def test_activity_cursor_and_invalid_or_expired_queries() -> None:
    service, session_id, _ = await setup()
    response = await service.list_activity(session_id=session_id, limit=1)
    assert response is not None and response.next_cursor is not None
    next_page = await service.list_activity(
        session_id=session_id, limit=1, cursor=response.next_cursor
    )
    assert next_page is not None and next_page.analyses[0]["id"] == "a2"
    assert (
        await service.list_activity(session_id=session_id, decision="bad") is not None
    )
    assert await service.list_activity(session_id="expired") is None
    equal_bounds = await service.list_activity(
        session_id=session_id, date_from=NOW, date_to=NOW
    )
    assert equal_bounds is not None and equal_bounds.analyses[0]["id"] == "a1"
    assert await service.get_analysis(session_id="expired", assessment_id="a1") is None
    assert await service.get_context(session_id="expired", assessment_id="a1") is None


async def test_legacy_context_is_best_effort_and_missing_assessment_is_hidden() -> None:
    service, session_id, _ = await setup()

    context = await service.get_context(session_id=session_id, assessment_id="a2")
    missing = await service.get_analysis(
        session_id=session_id, assessment_id="not-found"
    )

    assert context is not None
    assert context["trust"] == "best-effort reconstruction, historical"
    assert missing is None
    other = replace(assessment("other", decision=True), child_user_id="other")
    await service._assessments.save(other)
    assert (
        await service.get_context(session_id=session_id, assessment_id="other") is None
    )

    historical = assessment("legacy", decision=None, input_ids=(), input_hash=None)
    historical = replace(historical, window_start=None, window_end=None)
    await service._assessments.save(historical)
    empty_context = await service.get_context(
        session_id=session_id, assessment_id="legacy"
    )
    assert empty_context is not None and empty_context["messages"] == []


async def test_context_detects_changed_and_missing_messages() -> None:
    service, session_id, messages = await setup()
    await messages.update_text("m1", "Edited text")
    changed = await service.get_context(session_id=session_id, assessment_id="a1")
    assert changed is not None
    assert changed["trust"] == "exact message selection, content changed"
    messages._messages.pop(("connection", "provider-m2"))
    missing = await service.get_context(session_id=session_id, assessment_id="a1")
    assert missing is not None and missing["missing_message_ids"] == ["m2"]


async def test_uncertainty_view_distinguishes_semantic_and_operational_nulls() -> None:
    base = assessment("uncertain", decision=None, input_ids=("m1",))

    assert _uncertainty_view(
        replace(base, diagnostics={"semantic_uncertainty": True})
    ) == {
        "kind": "semantic",
        "label": "Semantic uncertainty",
    }
    assert _uncertainty_view(
        replace(base, diagnostics={"incomplete_media_evidence": True})
    ) == {
        "kind": "incomplete_media",
        "label": "Operational · incomplete media",
    }
    assert (
        _uncertainty_view(
            replace(
                base,
                diagnostics={
                    "incomplete_media_evidence": True,
                    "semantic_uncertainty": True,
                },
            )
        )["kind"]
        == "incomplete_media"
    )
    assert _uncertainty_view(replace(base, input_message_ids=())) == {
        "kind": "empty_context",
        "label": "Operational · empty context",
    }
    assert _uncertainty_view(replace(base, identity_verified=False)) == {
        "kind": "identity_unverified",
        "label": "Operational · unverified identity",
    }
    assert _uncertainty_view(base) == {
        "kind": "operational",
        "label": "Operational uncertainty",
    }
    assert (
        _uncertainty_view(assessment("positive", decision=True, input_ids=("m1",)))
        is None
    )


async def test_delivery_labels_and_helper_projections() -> None:
    action = ScheduledAction(
        id="action",
        user_id="guardian",
        type=ScheduledActionType.SEND_BOT_MESSAGE,
        execute_at_utc=NOW,
        timezone="UTC",
        status=ScheduledActionStatus.SUCCEEDED,
        payload={},
        error=None,
    )
    for status, reason, label in (
        (
            ParentAttentionOutcomeStatus.NOT_SENT,
            "pending_evaluation",
            "Pending evaluation",
        ),
        (
            ParentAttentionOutcomeStatus.NOT_SENT,
            "already_notified",
            "Skipped · already notified",
        ),
        (
            ParentAttentionOutcomeStatus.NOT_SENT,
            "not_parent_attention",
            "Not applicable",
        ),
        (ParentAttentionOutcomeStatus.NOT_SENT, "disabled", "Skipped"),
        (ParentAttentionOutcomeStatus.SCHEDULED, "scheduled", "Scheduled"),
        (ParentAttentionOutcomeStatus.SENT, "provider_confirmed", "Sent"),
        (ParentAttentionOutcomeStatus.FAILED, "failed", "Failed"),
        (ParentAttentionOutcomeStatus.INDETERMINATE, "unknown", "Unconfirmed"),
    ):
        outcome = ParentAttentionDeliveryOutcome(
            assessment_id="a",
            child_user_id="child",
            chat_id="chat",
            status=status,
            reason=reason,
        )
        assert _delivery_view(outcome, action)["label"] == label
    assert _delivery_view(None, None)["status"] == "unknown"
    assert _queue_view(None) is None
    assert _decision(assessment("x", decision=True)) == "yes"
    assert _decision(assessment("x", decision=False)) == "no"
    assert _decision(assessment("x", decision=None)) == "uncertain"
    cursor = _encode_cursor(NOW, "a")
    assert _decode_cursor(cursor) == (NOW, "a")
    assert _decode_cursor("bad") is None
    assert _decode_cursor("W10") is None


async def test_activity_includes_incident_badge_for_alerted_assessments() -> None:
    """When an incident repository is wired, activity views include incident info."""
    service, session_id, _ = await setup()
    incidents = InMemoryAlertedIncidentRepository()
    await incidents.create(
        AlertedIncident(
            id="inc-1",
            child_user_id="child",
            chat_id="class@g.us",
            alert_type="security",
            summary="Bullying",
            severity_summary="Bullying",
            notified_severity_summary="Bullying",
            evidence_message_ids=("m1",),
            assessment_ids=("a1",),
            last_seen_at=NOW,
            closed_at=None,
            related_incident_id=None,
            notification_version=1,
            created_at=NOW,
            updated_at=NOW,
        )
    )
    service._incidents = incidents

    response = await service.list_activity(session_id=session_id)
    assert response is not None
    # a1 has an incident
    a1 = next(r for r in response.analyses if r["id"] == "a1")
    assert a1["incident"] is not None
    assert a1["incident"]["id"] == "inc-1"
    assert a1["incident"]["status"] == "active"
    assert a1["incident"]["notification_version"] == 1
    # a2 has no incident
    a2 = next(r for r in response.analyses if r["id"] == "a2")
    assert a2["incident"] is None


async def test_activity_incident_null_when_no_incidents_repo() -> None:
    """Without an incidents repo, activity views have incident=None."""
    service, session_id, _ = await setup()
    response = await service.list_activity(session_id=session_id)
    assert response is not None
    for row in response.analyses:
        assert row["incident"] is None


async def test_activity_incident_shows_closed_status() -> None:
    """Closed incidents show status='closed' in the activity view."""
    service, session_id, _ = await setup()
    incidents = InMemoryAlertedIncidentRepository()
    await incidents.create(
        AlertedIncident(
            id="inc-closed",
            child_user_id="child",
            chat_id="class@g.us",
            alert_type="security",
            summary="Resolved issue",
            severity_summary="Resolved issue",
            notified_severity_summary="Resolved issue",
            evidence_message_ids=("m1",),
            assessment_ids=("a1",),
            last_seen_at=NOW - timedelta(hours=2),
            closed_at=NOW - timedelta(hours=1),
            related_incident_id=None,
            notification_version=2,
            created_at=NOW - timedelta(hours=3),
            updated_at=NOW - timedelta(hours=1),
        )
    )
    service._incidents = incidents

    response = await service.list_activity(
        session_id=session_id,
        date_from=NOW - timedelta(hours=4),
        date_to=NOW + timedelta(minutes=1),
    )
    assert response is not None
    a1 = next(r for r in response.analyses if r["id"] == "a1")
    assert a1["incident"] is not None
    assert a1["incident"]["status"] == "closed"
    assert a1["incident"]["notification_version"] == 2
