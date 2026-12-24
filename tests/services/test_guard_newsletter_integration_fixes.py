"""Focused regression tests for the newsletter integration fixes (PR #198)."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import pytest

from echo_v2.domain.guard_parent_feedback import (
    GuardFeedbackRating,
    GuardParentFeedback,
)
from echo_v2.domain.guard_parent_feedback_review import REVIEW_SCHEMA_VERSION
from echo_v2.services.guard_parent_feedback_review_payload import (
    RecoveredReviewContext,
    ReviewNotificationView,
    build_review_run_payload,
)
from echo_v2.services.ops_center_service import (
    OpsCenterService,
    OpsCenterSettings,
)

pytestmark = pytest.mark.asyncio
BASE = datetime(2026, 12, 13, 12, tzinfo=timezone.utc)


class _Mappings:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self._rows = rows

    def all(self) -> list[dict[str, Any]]:
        return self._rows

    def one(self) -> dict[str, Any]:
        assert len(self._rows) == 1
        return self._rows[0]


class _Result:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self._rows = rows

    def mappings(self) -> _Mappings:
        return _Mappings(self._rows)


class CaptureSession:
    """Records every executed SQL statement; returns one benign row.

    The row shape (status/count/last_at) satisfies the notification-outcome
    consumers; every other section passes captured rows through untouched.
    """

    def __init__(self) -> None:
        self.queries: list[str] = []

    async def execute(self, statement: Any, params: Any = None) -> _Result:
        sql = str(statement)
        self.queries.append(sql)
        return _Result(
            [
                {
                    "status": "sent",
                    "count": 0,
                    "last_at": None,
                    "unrecovered": 0,
                }
            ]
        )


class _SessionContext:
    def __init__(self, session: CaptureSession) -> None:
        self.session = session

    async def __aenter__(self) -> CaptureSession:
        return self.session

    async def __aexit__(self, *args: object) -> None:
        return None


def _feedback() -> GuardParentFeedback:
    return GuardParentFeedback(
        notification_action_id="action-1",
        guardian_user_id="guardian-001",
        child_user_id="child-001",
        guard_type="newsletter",
        assessment_id="assessment-1",
        rating=GuardFeedbackRating.NOT_HELPFUL,
        inbound_message_id="inbound-1",
        provider_timestamp=BASE,
        thank_you_scheduled=False,
        created_at=BASE,
        updated_at=BASE,
    )


def _context(analyzer_output: dict[str, Any]) -> RecoveredReviewContext:
    return RecoveredReviewContext(
        serialized_input={
            "context": {"chat_type": "channel", "timezone": "Asia/Jerusalem"},
            "messages": [{"id": "m1", "sender": "other", "text": "post"}],
            "window": {"start": "2026-12-13T00:00:00+00:00"},
        },
        completeness="verified",
        provenance="judge_snapshot",
        analyzer_output=analyzer_output,
        analyzer_model="gpt-6-luna",
        analyzer_prompt_version="newsletter-v1",
        analyzer_version="2026-12-13.2",
        evidence_message_ids=("m1",),
        assessment_created_at=BASE,
        assessment_id="assessment-1",
    )


def _notification() -> ReviewNotificationView:
    return ReviewNotificationView(
        template_name="guard_newsletter_alert_he_v2",
        language="he",
        selected_template="guard_newsletter_alert_he_v2",
        body_params=("Mikush", "ערוץ הכדורגל: הערוץ פרסם קישור לערוץ 18+"),
        sent_at=BASE,
    )


def _build(analyzer_output: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return build_review_run_payload(
        context=_context(analyzer_output),
        guard_type="newsletter",
        notification=_notification(),
        feedback=_feedback(),
        triggering_rating="helpful",
        job_created_at=BASE,
    )


def test_newsletter_review_payload_uses_parent_should_know() -> None:
    payload = _build(
        {
            "parent_should_know": True,
            "summary": "סיכום",
            "reason": "reason",
            "evidence_message_ids": ["m1"],
        }
    )
    decision = payload["outputs"]["analyzer_decision"]
    # The binary newsletter decision — never Exposure fields.
    assert decision["parent_should_know"] is True
    assert "significant_exposure" not in decision
    assert "exposure_category" not in decision
    # No child-role field exists on this contract.
    assert "child_role" not in decision
    assert payload["metadata"]["review_schema_version"] == REVIEW_SCHEMA_VERSION


def test_newsletter_review_payload_rejects_exposure_shaped_outputs() -> None:
    # A legacy Exposure-shaped analyzer output must not produce an
    # Exposure-shaped review decision for a newsletter job.
    payload = _build(
        {
            "significant_exposure": True,
            "category": "bullying",
            "parent_should_know": False,
        }
    )
    decision = payload["outputs"]["analyzer_decision"]
    assert decision["parent_should_know"] is False
    assert "significant_exposure" not in decision


async def test_notifications_section_includes_newsletter_outcomes() -> None:
    session = CaptureSession()
    service = OpsCenterService(
        session_factory=None,  # type: ignore[arg-type]
        settings=OpsCenterSettings(),
    )
    result = await service._notifications(session, BASE, BASE)
    assert result["available"] is True
    assert "newsletter_outcomes" in result
    kind_queries = [q for q in session.queries if "payload->>'kind' = :kind" in q]
    # Per-kind outcome stats: security, exposure AND newsletter.
    assert len(kind_queries) == 3
    assert any("guard_newsletter_alert" in q for q in kind_queries)
    # The notification action filter covers all three Guard kinds.
    assert any(
        "'guard_parent_attention', 'guard_exposure_alert', 'guard_newsletter_alert'"
        in q
        for q in session.queries
    )


async def test_guard_analysis_section_reports_newsletter_volume() -> None:
    session = CaptureSession()
    service = OpsCenterService(
        session_factory=None,  # type: ignore[arg-type]
        settings=OpsCenterSettings(),
    )
    result = await service._guard_analysis(session, BASE, BASE)
    assert "newsletter" in result
    assert "newsletter_versions" in result
    # Newsletter assessment volume, versions and decision trends query the
    # new table with the 'newsletter' analyzer label.
    assert any("guard_newsletter_assessments" in q for q in session.queries)
    assert any("'newsletter' AS analyzer" in q for q in session.queries), (
        "decision trends include the newsletter analyzer label"
    )
    # Analyzer execution metrics cover the newsletter operation.
    execution = [q for q in session.queries if "priced_invocations" in q]
    assert execution, "ai execution metrics query not issued"
    assert "'guard_newsletter'" in execution[0]
