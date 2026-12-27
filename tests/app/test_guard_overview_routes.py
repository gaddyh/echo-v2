"""Route-level tests for the Guard Overview product dashboard.

Covers page serving, admin session gating for the new read-only overview
endpoints, parameter validation, and the overview page's JavaScript
(parses, renders incident drill-down attributes, keeps zero distinct from
N/A, and reuses the shared agreement components). The router wiring is the
same build_guard_operations_router used by the Operations Center tests;
the fake services follow the same pattern as
tests/app/test_guard_operations_routes.py.
"""

from __future__ import annotations

import shutil
import subprocess

import pytest

from echo_v2.app.guard_admin_dashboard_page import ADMIN_DASHBOARD_PAGE
from echo_v2.app.guard_agreement_components import GUARD_AGREEMENT_CSS
from echo_v2.app.guard_overview_page import GUARD_OVERVIEW_PAGE
from echo_v2.persistence.waiting_list_tokens import InMemoryWaitingListSessionRepository
from echo_v2.services.waiting_list_token_service import WaitingListTokenService
from tests.app.test_guard_operations_routes import (
    FakeOperationsService,
    FakeOpsSnapshot,
    FakeRegressionCandidatesService,
    _client,
)


class FakeIncidentReviewService:
    """Static incident-review service for route-level tests."""

    def __init__(self) -> None:
        self.review_calls: list[dict[str, object]] = []
        self.history_calls: list[dict[str, object]] = []

        class _Session:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *args: object) -> None:
                return None

            async def commit(self) -> None:
                return None

        self.session_factory = _Session

    async def record_review(self, **kwargs):
        self.review_calls.append(kwargs)
        if kwargs.get("incident_id") == "inc-404":
            return None
        if kwargs.get("verdict") == "false_positive" and kwargs.get("ground_truth"):
            raise ValueError(
                "the expected policy decision contradicts the overall verdict"
            )
        return {
            "available": True,
            "review": {
                "id": "review-1",
                "incident_id": kwargs.get("incident_id"),
                "assessment_id": kwargs.get("assessment_id"),
                "guard_type": "security",
                "verdict": kwargs.get("verdict"),
                "ground_truth": {
                    "decision": True,
                    "category": "bullying",
                    "child_role": None,
                    "source": "incident_review",
                },
                "corrections": kwargs.get("corrections") or {},
                "feedback_text": kwargs.get("feedback_text"),
                "reviewer_user_id": kwargs.get("reviewer_user_id"),
                "reviewed_at": "2026-12-14T12:30:00+00:00",
            },
            "candidate": {"status": "awaiting_approval", "source": "incident_review"},
        }

    async def review_history(self, **kwargs):
        self.history_calls.append(kwargs)
        return {
            "available": True,
            "incident_id": kwargs.get("incident_id"),
            "assessment_id": kwargs.get("assessment_id"),
            "latest": {
                "verdict": "correct_alert",
                "created_at": "2026-12-14T12:30:00+00:00",
                "reviewer_user_id": "admin",
            },
            "history": [
                {
                    "verdict": "correct_alert",
                    "created_at": "2026-12-14T12:30:00+00:00",
                    "reviewer_user_id": "admin",
                    "feedback_text": "looked right",
                }
            ],
        }


class FakeGuardOverviewService:
    """Static guard-overview service for route-level tests."""

    def __init__(self) -> None:
        self.overview_calls: list[dict[str, object]] = []
        self.incident_calls: list[dict[str, object]] = []
        self.failure_calls: list[dict[str, object]] = []
        self.detail_calls: list[dict[str, object]] = []
        self.human_feedback_calls: list[dict[str, object]] = []
        self.parent_feedback_calls: list[dict[str, object]] = []
        self.payload = {
            "generated_at": "2026-12-14T12:00:00+00:00",
            "period": "24h",
            "period_since": "2026-12-13T12:00:00+00:00",
            "sections": {
                "incidents": {
                    "available": True,
                    "totals": {
                        "cumulative_retained": 3,
                        "period": 1,
                        "today": 1,
                        "last_7d": 2,
                        "last_30d": 3,
                        "open": 1,
                        "recurrences": 1,
                        "re_notified": 1,
                    },
                    "by_type": {
                        "security": {
                            "cumulative_retained": 2,
                            "period": 1,
                            "today": 1,
                            "last_7d": 1,
                            "last_30d": 2,
                            "open": 1,
                            "recurrences": 0,
                            "re_notified": 1,
                        },
                        "exposure": {
                            "cumulative_retained": 1,
                            "period": 0,
                            "today": 0,
                            "last_7d": 1,
                            "last_30d": 1,
                            "open": 0,
                            "recurrences": 1,
                            "re_notified": 0,
                        },
                        "newsletter": {
                            "cumulative_retained": 0,
                            "period": 0,
                            "today": 0,
                            "last_7d": 0,
                            "last_30d": 0,
                            "open": 0,
                            "recurrences": 0,
                            "re_notified": 0,
                        },
                    },
                },
                "assessments": {
                    "available": True,
                    "security": {
                        "period": 1,
                        "today": 1,
                        "last_7d": 1,
                        "last_30d": 2,
                        "cumulative": 2,
                    },
                    "exposure": {
                        "period": 0,
                        "today": 0,
                        "last_7d": 1,
                        "last_30d": 1,
                        "cumulative": 1,
                    },
                    "newsletter": {
                        "period": 0,
                        "today": 0,
                        "last_7d": 0,
                        "last_30d": 0,
                        "cumulative": 0,
                    },
                    "exposure_categories": {
                        "bullying": {
                            "period": 1,
                            "today": 1,
                            "last_7d": 1,
                            "last_30d": 1,
                            "cumulative": 1,
                        }
                    },
                },
                "categories": {
                    "available": True,
                    "rows": [
                        {
                            "key": "bullying",
                            "label": "Bullying",
                            "cells": {
                                "security": {
                                    "supported": True,
                                    "category": "bullying",
                                    "count": 2,
                                },
                                "exposure": {
                                    "supported": True,
                                    "category": "bullying",
                                    "count": 1,
                                },
                                "newsletter": {
                                    "supported": False,
                                    "category": None,
                                    "count": None,
                                },
                            },
                            "total": 3,
                        },
                        {
                            "key": "unclassified",
                            "label": "Unclassified",
                            "cells": {
                                "security": {
                                    "supported": True,
                                    "category": "unclassified",
                                    "count": 0,
                                },
                                "exposure": {
                                    "supported": True,
                                    "category": "unclassified",
                                    "count": 0,
                                },
                                "newsletter": {
                                    "supported": True,
                                    "category": "unclassified",
                                    "count": 0,
                                },
                            },
                            "total": 0,
                        },
                    ],
                    "totals": {
                        "security": 2,
                        "exposure": 1,
                        "newsletter": 0,
                        "total": 3,
                    },
                },
                "feedback": {
                    "available": True,
                    "ratings": {"helpful": 1},
                    "helpful": 1,
                    "not_helpful": 0,
                    "helpful_share": 1.0,
                    "feedback_eligible_sent": 2,
                    "feedback_rated": 1,
                    "response_rate": 0.5,
                },
                "latency": {
                    "available": True,
                    "p50_s": 1800.0,
                    "p95_s": 2400.0,
                    "notified_incidents": 1,
                },
                "monitoring": {
                    "available": True,
                    "guard_users": 9,
                    "connected_users": 8,
                    "disconnected_users": 1,
                    "notes": "Guard users = children with an active guardian link.",
                },
            },
        }

    async def overview(self, **kwargs):
        self.overview_calls.append(kwargs)
        return {**self.payload, "period": kwargs.get("period", "24h")}

    async def list_cognitive_metric(self, **kwargs):
        self.cognitive_metric_calls = kwargs
        return {"metric": kwargs["metric"], "total_matching": 2, "items": []}

    async def list_technical_failures(self, **kwargs):
        self.failure_calls.append(kwargs)
        return {
            "generated_at": "2026-12-14T12:00:00+00:00",
            "status": kwargs.get("status"),
            "window": kwargs.get("window", "all"),
            "since": None,
            "total_matching": 1,
            "next_cursor": None,
            "items": [
                {
                    "logical_ref": "guard_cognitive:child-1:chat-1@c.us",
                    "child_user_id": "child-1",
                    "chat_id": "chat-1@c.us",
                    "child_name": "Shay",
                    "status": "terminal",
                    "failed_attempts": 2,
                    "last_failed_at": "2026-12-14T10:00:00+00:00",
                    "retry_scheduled_at": None,
                    "retry_reason": None,
                    "last_failure_code": "ProviderError",
                }
            ],
        }

    async def incident_detail(self, **kwargs):
        self.detail_calls.append(kwargs)
        if kwargs.get("incident_id") == "inc-404":
            return None
        return {
            "available": True,
            "incident": {
                "id": kwargs.get("incident_id"),
                "alert_type": "security",
                "category": "bullying",
                "child_user_id": "child-1",
                "chat_id": "c@c.us",
                "child_name": "Shay",
                "chat_name": "Best friends",
                "summary": "summary",
                "severity_summary": "summary",
                "created_at": "2026-12-14T10:00:00+00:00",
                "last_seen_at": "2026-12-14T11:00:00+00:00",
                "closed_at": None,
                "related_incident_id": None,
                "notification_version": 1,
                "open": True,
            },
            "assessments": [
                {
                    "id": "a1",
                    "created_at": "2026-12-14T10:20:00+00:00",
                    "parent_should_know": True,
                    "child_role": "target",
                    "category": "bullying",
                    "summary": "Bullying messages detected",
                    "reason": "Repeated insults",
                    "window_start": "2026-12-14T09:00:00+00:00",
                    "window_end": "2026-12-14T10:00:00+00:00",
                    "model": "gpt-6-luna",
                    "analyzer_version": "2026-12-21.1",
                    "prompt_version": "cognitive-v1-hebrew-draft",
                    "cognitive_status": "ready",
                    "cognitive_policy_decision": "alert",
                    "evidence_count": 1,
                    "input_count": 2,
                    "cognitive_harms": [
                        {"harm_id": "H1", "severity": "high", "likelihood": "evident"}
                    ],
                    "cognitive_event_role_counts": {"target": 1},
                    "cognitive_reality_counts": {"occurred": 1},
                    "cognitive_communication_mode_counts": {"literal": 1},
                }
            ],
            "messages": [
                {
                    "id": "m1",
                    "sender_name": "Peer",
                    "sender_id": "peer-1",
                    "direction": "inbound",
                    "timestamp": "2026-12-14T09:00:00+00:00",
                    "created_at": "2026-12-14T09:00:05+00:00",
                    "message_type": "text",
                    "text": "stored message text",
                    "evidence": False,
                }
            ],
            "messages_truncated": False,
            "notifications": [],
            "related_incidents": [
                {
                    "id": kwargs.get("incident_id"),
                    "alert_type": "security",
                    "category": "bullying",
                    "created_at": "2026-12-14T10:00:00+00:00",
                    "last_seen_at": "2026-12-14T11:00:00+00:00",
                    "closed_at": None,
                    "notification_version": 1,
                    "related_incident_id": None,
                    "summary": "summary",
                }
            ],
            "reviews": [
                {
                    "id": "review-1",
                    "assessment_id": "a1",
                    "verdict": "correct_alert",
                    "ground_truth": {
                        "decision": True,
                        "category": "bullying",
                        "child_role": None,
                        "source": "incident_review",
                    },
                    "corrections": {"severity": "high"},
                    "feedback_text": "prior feedback",
                    "reviewer_user_id": "admin",
                    "reviewed_at": "2026-12-14T11:30:00+00:00",
                    "history_events": 1,
                }
            ],
            "notes": "stored rows",
        }

    async def list_incidents(self, **kwargs):
        self.incident_calls.append(kwargs)
        return {
            "generated_at": "2026-12-14T12:00:00+00:00",
            "alert_type": kwargs.get("alert_type"),
            "status": kwargs.get("status"),
            "category": kwargs.get("category"),
            "category_group": kwargs.get("category_group"),
            "window": kwargs.get("window", "all"),
            "since": None,
            "total_matching": 1,
            "next_cursor": None,
            "items": [
                {
                    "id": "inc-1",
                    "alert_type": "security",
                    "category": "bullying",
                    "child_user_id": "child-1",
                    "chat_id": "c@c.us",
                    "child_name": "Shay",
                    "summary": "summary",
                    "severity_summary": "summary",
                    "created_at": "2026-12-14T10:00:00+00:00",
                    "last_seen_at": "2026-12-14T10:00:00+00:00",
                    "closed_at": None,
                    "related_incident_id": None,
                    "notification_version": 1,
                    "assessment_count": 2,
                    "evidence_count": 3,
                }
            ],
        }

    async def list_human_feedback(self, **kwargs):
        self.human_feedback_calls.append(kwargs)
        return {
            "generated_at": "2026-12-14T12:00:00+00:00",
            "classification": kwargs.get("classification"),
            "stage": kwargs.get("stage"),
            "source": kwargs.get("source"),
            "window": kwargs.get("window", "all"),
            "since": None,
            "total_matching": 1,
            "next_cursor": None,
            "items": [
                {
                    "kind": "situation",
                    "unit_id": "a1:S1",
                    "source": "cognitive_judge",
                    "reviewed_at": "2026-12-14T11:00:00+00:00",
                    "reviewer_user_id": "admin",
                    "child_user_id": "child-1",
                    "child_name": "Shay",
                    "verdict": "both_incorrect",
                    "classification": "confirmed_false_positive",
                    "analyzer_decision": "alert",
                    "judge_decision": "no_alert",
                    "human_decision": "no_alert",
                    "stage_corrections": {
                        "severity": [
                            {"harm_id": "H1", "expected": {"harm_severity": "low"}}
                        ]
                    },
                    "evaluation_id": "eval-1",
                    "incident_id": None,
                    "assessment_id": "a1",
                    "situation_key": "S1",
                }
            ],
        }

    async def list_parent_feedback(self, **kwargs):
        self.parent_feedback_calls.append(kwargs)
        return {
            "generated_at": "2026-12-14T12:00:00+00:00",
            "rating": kwargs.get("rating"),
            "window": kwargs.get("window", "all"),
            "since": None,
            "total_matching": 1,
            "next_cursor": None,
            "items": [
                {
                    "notification_action_id": "action-1",
                    "guardian_user_id": "guardian-1",
                    "child_user_id": "child-1",
                    "guard_type": "security",
                    "assessment_id": "a1",
                    "rating": "not_helpful",
                    "created_at": "2026-12-14T11:00:00+00:00",
                    "guardian_name": "Parent",
                    "child_name": "Shay",
                    "incident_id": "inc-1",
                }
            ],
        }


async def _admin_session(tokens: WaitingListTokenService) -> str:
    session_id, _ = await tokens.issue(user_id="admin")
    return session_id


def test_operations_center_links_to_guard_overview() -> None:
    # Discoverable navigation between the two dashboards, both ways.
    assert 'href="/debug/guard/overview"' in ADMIN_DASHBOARD_PAGE
    assert 'href="/debug/guard/admin"' in GUARD_OVERVIEW_PAGE


def test_pages_embed_shared_agreement_css_inside_style_element() -> None:
    # The shared agreement CSS must be embedded inside the page's <style>
    # element; concatenating it after </style> renders raw CSS as visible
    # page text and leaves the agreement matrices unstyled.
    for page in (GUARD_OVERVIEW_PAGE, ADMIN_DASHBOARD_PAGE):
        style = page.split("<style>", 1)[1].split("</style>", 1)[0]
        assert GUARD_AGREEMENT_CSS in style


async def test_guard_overview_page_serves_product_dashboard() -> None:
    sessions = InMemoryWaitingListSessionRepository()
    tokens = WaitingListTokenService(sessions)
    service = FakeOperationsService()
    async with _client(service, tokens) as client:
        page = await client.get("/debug/guard/overview")

    assert page.status_code == 200
    assert "Echo Guard Overview" in page.text
    # The shared single implementation of the agreement matrices is embedded.
    assert "handleAgreementClick" in page.text
    assert "agreement-cell" in page.text
    assert "Operations Center" in page.text
    # The Feedback & Regression Candidates section is present with its
    # loaders, actions and refresh hook wired into the page lifecycle.
    assert 'id="candidates"' in page.text
    assert "loadRegressionCandidates" in page.text
    assert "refreshRegressionCandidates" in page.text
    assert "decideRegressionCandidate" in page.text
    assert "data-candidate-decision" in page.text
    assert "Approval records the decision only" in page.text
    assert page.headers["cache-control"] == "no-store"
    lowered = GUARD_OVERVIEW_PAGE.lower()
    for forbidden in (
        "management_token",
        "qr_image",
        "api_key",
        "webhook_token",
        "credentials",
    ):
        assert forbidden not in lowered


def test_guard_overview_explanations_are_collapsible_and_scoped() -> None:
    for label in (
        "About incident counts",
        "About agreement",
        "About Gold candidates",
        "About accuracy estimates",
        "About reporting periods",
    ):
        assert f"<summary>{label}</summary>" in GUARD_OVERVIEW_PAGE
        assert f"<summary>{label}</summary>" not in ADMIN_DASHBOARD_PAGE
    assert '<details class="metric-note" id="candidates-caption">' in (
        GUARD_OVERVIEW_PAGE
    )
    assert '<details class="metric-note" open' not in GUARD_OVERVIEW_PAGE


def test_guard_overview_page_defaults_to_last_24_hours() -> None:
    # The reporting-period selector defaults to the last 24 hours; all
    # period options stay available and all-time is no longer preselected.
    selector = GUARD_OVERVIEW_PAGE.split("<select", 1)[1].split("</select>", 1)[0]
    assert '<option value="24h" selected>Last 24 hours</option>' in selector
    assert 'value="all" selected' not in selector
    for option in ('value="7d"', 'value="30d"', 'value="all"'):
        assert option in selector


def test_guard_overview_quality_period_selector_is_independent() -> None:
    # "How accurate are we?" carries its own estimation-period selector:
    # it defaults to the bounded-window architecture cutover (the
    # representative review queue's population) and offers only the rolling
    # windows, all clamped server-side to that cutover. The dashboard
    # selector keeps its own default and options untouched.
    quality = GUARD_OVERVIEW_PAGE.split('id="quality-period-select"', 1)[1].split(
        "</select>", 1
    )[0]
    assert (
        '<option value="all" selected>Since 50-message architecture cutover' in quality
    )
    for option in ('value="24h"', 'value="7d"', 'value="30d"'):
        assert option in quality
    assert 'value="today"' not in quality
    dashboard = GUARD_OVERVIEW_PAGE.split('id="judge-period"', 1)[1].split(
        "</select>", 1
    )[0]
    assert '<option value="24h" selected>Last 24 hours</option>' in dashboard
    assert 'value="today"' not in dashboard
    # The estimates fetch reads the section selector, never the dashboard
    # selector, and the orphaned queue-stats loader is gone.
    assert (
        "quality-estimates?period='+$('quality-period-select').value"
        in GUARD_OVERVIEW_PAGE
    )
    assert (
        "quality-estimates?period='+$('judge-period').value" not in GUARD_OVERVIEW_PAGE
    )
    assert "loadReviewStats" not in GUARD_OVERVIEW_PAGE


async def test_guard_overview_requires_admin_and_returns_snapshot() -> None:
    sessions = InMemoryWaitingListSessionRepository()
    tokens = WaitingListTokenService(sessions)
    admin_session = await _admin_session(tokens)
    guardian_session, _ = await tokens.issue(user_id="guardian")
    service = FakeOperationsService()
    overview = FakeGuardOverviewService()
    async with _client(
        service, tokens, {"admin"}, FakeOpsSnapshot(), overview=overview
    ) as client:
        ok = await client.get(
            "/api/debug/guard/admin/overview",
            params={"period": "today"},
            cookies={"wls": admin_session},
        )
        all_time = await client.get(
            "/api/debug/guard/admin/overview",
            params={"period": "all"},
            cookies={"wls": admin_session},
        )
        non_admin = await client.get(
            "/api/debug/guard/admin/overview", cookies={"wls": guardian_session}
        )
        bad_period = await client.get(
            "/api/debug/guard/admin/overview",
            params={"period": "15m"},
            cookies={"wls": admin_session},
        )
    async with _client(service, tokens, {"admin"}, FakeOpsSnapshot()) as client:
        unwired = await client.get(
            "/api/debug/guard/admin/overview", cookies={"wls": admin_session}
        )

    assert ok.status_code == 200
    assert ok.json()["period"] == "today"
    assert ok.json()["sections"]["incidents"]["totals"]["today"] == 1
    assert (
        ok.json()["sections"]["incidents"]["by_type"]["newsletter"][
            "cumulative_retained"
        ]
        == 0
    )
    # All time stays an accepted reporting period (the API default when no
    # period is passed); the page selector itself now defaults to 24h.
    assert all_time.status_code == 200
    assert all_time.json()["period"] == "all"
    assert overview.overview_calls == [{"period": "today"}, {"period": "all"}]
    assert non_admin.status_code == 401
    assert bad_period.status_code == 422
    assert unwired.status_code == 503


async def test_guard_overview_incidents_drilldown_validates_and_filters() -> None:
    sessions = InMemoryWaitingListSessionRepository()
    tokens = WaitingListTokenService(sessions)
    admin_session = await _admin_session(tokens)
    service = FakeOperationsService()
    overview = FakeGuardOverviewService()
    async with _client(
        service, tokens, {"admin"}, FakeOpsSnapshot(), overview=overview
    ) as client:
        ok = await client.get(
            "/api/debug/guard/admin/overview/incidents",
            params={
                "alert_type": "newsletter",
                "window": "7d",
                "status": "open",
            },
            cookies={"wls": admin_session},
        )
        ok_category = await client.get(
            "/api/debug/guard/admin/overview/incidents",
            params={
                "alert_type": "security",
                "category": "bullying",
                "window": "all",
            },
            cookies={"wls": admin_session},
        )
        ok_group = await client.get(
            "/api/debug/guard/admin/overview/incidents",
            params={"category_group": "violence", "window": "all"},
            cookies={"wls": admin_session},
        )
        unauthorized = await client.get("/api/debug/guard/admin/overview/incidents")
        bad_type = await client.get(
            "/api/debug/guard/admin/overview/incidents",
            params={"alert_type": "wfm"},
            cookies={"wls": admin_session},
        )
        bad_status = await client.get(
            "/api/debug/guard/admin/overview/incidents",
            params={"status": "escalated"},
            cookies={"wls": admin_session},
        )
        bad_window = await client.get(
            "/api/debug/guard/admin/overview/incidents",
            params={"window": "15m"},
            cookies={"wls": admin_session},
        )
        bad_category = await client.get(
            "/api/debug/guard/admin/overview/incidents",
            params={"category": "not_a_category"},
            cookies={"wls": admin_session},
        )
        bad_group = await client.get(
            "/api/debug/guard/admin/overview/incidents",
            params={"category_group": "not_a_group"},
            cookies={"wls": admin_session},
        )

    assert ok.status_code == 200
    assert ok.json()["total_matching"] == 1
    assert ok.json()["items"][0]["assessment_count"] == 2
    assert overview.incident_calls == [
        {
            "alert_type": "newsletter",
            "status": "open",
            "category": None,
            "category_group": None,
            "window": "7d",
            "limit": 50,
            "before_created_at": None,
            "before_id": None,
        },
        {
            "alert_type": "security",
            "status": None,
            "category": "bullying",
            "category_group": None,
            "window": "all",
            "limit": 50,
            "before_created_at": None,
            "before_id": None,
        },
        {
            "alert_type": None,
            "status": None,
            "category": None,
            "category_group": "violence",
            "window": "all",
            "limit": 50,
            "before_created_at": None,
            "before_id": None,
        },
    ]
    # The drill-down preserves the original analyzer category per row.
    assert ok_category.json()["items"][0]["category"] == "bullying"
    assert ok_group.json()["category_group"] == "violence"
    assert unauthorized.status_code == 401
    assert bad_type.status_code == 422
    assert bad_status.status_code == 422
    assert bad_window.status_code == 422
    assert bad_category.status_code == 422
    assert bad_group.status_code == 422


async def test_guard_overview_cognitive_metric_requires_admin_and_validates() -> None:
    tokens = WaitingListTokenService(InMemoryWaitingListSessionRepository())
    admin_session = await _admin_session(tokens)
    overview = FakeGuardOverviewService()
    path = "/api/debug/guard/admin/overview/cognitive-metric"
    async with _client(
        FakeOperationsService(), tokens, {"admin"}, FakeOpsSnapshot(), overview=overview
    ) as client:
        params = {"metric": "situations_unknown", "window": "7d"}
        unauthorized = await client.get(path, params=params)
        ok = await client.get(path, params=params, cookies={"wls": admin_session})
        invalid = await client.get(
            path, params={**params, "metric": "bad"}, cookies={"wls": admin_session}
        )
        invalid_window = await client.get(
            path, params={**params, "window": "bad"}, cookies={"wls": admin_session}
        )
    assert unauthorized.status_code == 401
    assert ok.status_code == 200
    assert ok.json()["total_matching"] == 2
    assert overview.cognitive_metric_calls == {
        "metric": "situations_unknown",
        "window": "7d",
        "limit": 50,
        "offset": 0,
    }
    assert invalid.status_code == 422
    assert invalid_window.status_code == 422


async def test_guard_overview_technical_failures_drilldown_validates_and_filters() -> (
    None
):
    sessions = InMemoryWaitingListSessionRepository()
    tokens = WaitingListTokenService(sessions)
    admin_session = await _admin_session(tokens)
    service = FakeOperationsService()
    overview = FakeGuardOverviewService()
    async with _client(
        service, tokens, {"admin"}, FakeOpsSnapshot(), overview=overview
    ) as client:
        ok = await client.get(
            "/api/debug/guard/admin/overview/technical-failures",
            params={"status": "terminal", "window": "7d"},
            cookies={"wls": admin_session},
        )
        unauthorized = await client.get(
            "/api/debug/guard/admin/overview/technical-failures"
        )
        bad_status = await client.get(
            "/api/debug/guard/admin/overview/technical-failures",
            params={"status": "resolved"},
            cookies={"wls": admin_session},
        )
        bad_window = await client.get(
            "/api/debug/guard/admin/overview/technical-failures",
            params={"window": "15m"},
            cookies={"wls": admin_session},
        )
        bad_cursor = await client.get(
            "/api/debug/guard/admin/overview/technical-failures",
            params={"before_ref": "guard_cognitive:a:b"},
            cookies={"wls": admin_session},
        )
    async with _client(service, tokens, {"admin"}, FakeOpsSnapshot()) as client:
        unwired = await client.get(
            "/api/debug/guard/admin/overview/technical-failures",
            cookies={"wls": admin_session},
        )

    assert ok.status_code == 200
    assert ok.json()["total_matching"] == 1
    assert ok.json()["items"][0]["status"] == "terminal"
    assert overview.failure_calls == [
        {
            "status": "terminal",
            "window": "7d",
            "limit": 50,
            "before_last_failed_at": None,
            "before_ref": None,
        }
    ]
    assert unauthorized.status_code == 401
    assert bad_status.status_code == 422
    assert bad_window.status_code == 422
    assert bad_cursor.status_code == 422
    assert unwired.status_code == 503


async def test_guard_overview_human_feedback_drilldown_requires_admin_and_validates() -> (
    None,
):
    sessions = InMemoryWaitingListSessionRepository()
    tokens = WaitingListTokenService(sessions)
    admin_session = await _admin_session(tokens)
    service = FakeOperationsService()
    overview = FakeGuardOverviewService()
    async with _client(
        service, tokens, {"admin"}, FakeOpsSnapshot(), overview=overview
    ) as client:
        ok = await client.get(
            "/api/debug/guard/admin/overview/human-feedback"
            "?classification=confirmed_false_positive&stage=severity"
            "&source=cognitive_judge&window=7d",
            cookies={"wls": admin_session},
        )
        unauthorized = await client.get(
            "/api/debug/guard/admin/overview/human-feedback"
        )
        bad_classification = await client.get(
            "/api/debug/guard/admin/overview/human-feedback",
            params={"classification": "confirmed_great"},
            cookies={"wls": admin_session},
        )
        bad_stage = await client.get(
            "/api/debug/guard/admin/overview/human-feedback",
            params={"stage": "discovery"},
            cookies={"wls": admin_session},
        )
        bad_source = await client.get(
            "/api/debug/guard/admin/overview/human-feedback",
            params={"source": "parent"},
            cookies={"wls": admin_session},
        )
        bad_window = await client.get(
            "/api/debug/guard/admin/overview/human-feedback",
            params={"window": "last-year"},
            cookies={"wls": admin_session},
        )
        bad_cursor = await client.get(
            "/api/debug/guard/admin/overview/human-feedback",
            params={"before_reviewed_at": "2026-12-14T00:00:00+00:00"},
            cookies={"wls": admin_session},
        )
    async with _client(service, tokens, {"admin"}, FakeOpsSnapshot()) as client:
        unwired = await client.get(
            "/api/debug/guard/admin/overview/human-feedback",
            cookies={"wls": admin_session},
        )

    assert ok.status_code == 200
    body = ok.json()
    assert body["total_matching"] == 1
    # The situation unit carries the investigation links (the shared
    # Cognitive Judge panel) and the human-confirmed stage corrections.
    assert body["items"][0]["evaluation_id"] == "eval-1"
    assert body["items"][0]["classification"] == "confirmed_false_positive"
    assert body["items"][0]["stage_corrections"]["severity"][0]["harm_id"] == "H1"
    assert overview.human_feedback_calls == [
        {
            "classification": "confirmed_false_positive",
            "stage": "severity",
            "source": "cognitive_judge",
            "level": None,
            "window": "7d",
            "limit": 50,
            "before_reviewed_at": None,
            "before_unit_id": None,
        }
    ]
    assert unauthorized.status_code == 401
    assert bad_classification.status_code == 422
    assert bad_stage.status_code == 422
    assert bad_source.status_code == 422
    assert bad_window.status_code == 422
    assert bad_cursor.status_code == 422
    assert unwired.status_code == 503


async def test_guard_overview_parent_feedback_drilldown_requires_admin_and_validates() -> (
    None,
):
    sessions = InMemoryWaitingListSessionRepository()
    tokens = WaitingListTokenService(sessions)
    admin_session = await _admin_session(tokens)
    service = FakeOperationsService()
    overview = FakeGuardOverviewService()
    async with _client(
        service, tokens, {"admin"}, FakeOpsSnapshot(), overview=overview
    ) as client:
        ok = await client.get(
            "/api/debug/guard/admin/overview/parent-feedback"
            "?rating=not_helpful&window=30d",
            cookies={"wls": admin_session},
        )
        unauthorized = await client.get(
            "/api/debug/guard/admin/overview/parent-feedback"
        )
        bad_rating = await client.get(
            "/api/debug/guard/admin/overview/parent-feedback",
            params={"rating": "maybe"},
            cookies={"wls": admin_session},
        )
        bad_window = await client.get(
            "/api/debug/guard/admin/overview/parent-feedback",
            params={"window": "last-year"},
            cookies={"wls": admin_session},
        )
        bad_cursor = await client.get(
            "/api/debug/guard/admin/overview/parent-feedback",
            params={"before_created_at": "2026-12-14T00:00:00+00:00"},
            cookies={"wls": admin_session},
        )
    async with _client(service, tokens, {"admin"}, FakeOpsSnapshot()) as client:
        unwired = await client.get(
            "/api/debug/guard/admin/overview/parent-feedback",
            cookies={"wls": admin_session},
        )

    assert ok.status_code == 200
    body = ok.json()
    assert body["total_matching"] == 1
    # The record resolves the associated incident through the
    # notification action — the drill-down reuses the incident
    # investigation, and a rating is never an analyzer-correctness label.
    assert body["items"][0]["incident_id"] == "inc-1"
    assert body["items"][0]["rating"] == "not_helpful"
    assert overview.parent_feedback_calls == [
        {
            "rating": "not_helpful",
            "window": "30d",
            "limit": 50,
            "before_created_at": None,
            "before_key": None,
        }
    ]
    assert unauthorized.status_code == 401
    assert bad_rating.status_code == 422
    assert bad_window.status_code == 422
    assert bad_cursor.status_code == 422
    assert unwired.status_code == 503


async def test_guard_overview_incident_detail_requires_admin_and_serves_stored_rows() -> (
    None,
):
    sessions = InMemoryWaitingListSessionRepository()
    tokens = WaitingListTokenService(sessions)
    admin_session = await _admin_session(tokens)
    service = FakeOperationsService()
    overview = FakeGuardOverviewService()
    async with _client(
        service, tokens, {"admin"}, FakeOpsSnapshot(), overview=overview
    ) as client:
        ok = await client.get(
            "/api/debug/guard/admin/overview/incidents/inc-1",
            cookies={"wls": admin_session},
        )
        missing = await client.get(
            "/api/debug/guard/admin/overview/incidents/inc-404",
            cookies={"wls": admin_session},
        )
        unauthorized = await client.get(
            "/api/debug/guard/admin/overview/incidents/inc-1"
        )
    async with _client(service, tokens, {"admin"}, FakeOpsSnapshot()) as client:
        unwired = await client.get(
            "/api/debug/guard/admin/overview/incidents/inc-1",
            cookies={"wls": admin_session},
        )

    assert ok.status_code == 200
    assert ok.json()["incident"]["id"] == "inc-1"
    assert ok.json()["incident"]["open"] is True
    assert ok.json()["messages"][0]["text"] == "stored message text"
    assert overview.detail_calls == [
        {"incident_id": "inc-1"},
        {"incident_id": "inc-404"},
    ]
    assert missing.status_code == 404
    assert unauthorized.status_code == 401
    assert unwired.status_code == 503


async def test_guard_overview_incident_review_endpoints_require_admin_and_validate() -> (
    None
):
    sessions = InMemoryWaitingListSessionRepository()
    tokens = WaitingListTokenService(sessions)
    admin_session = await _admin_session(tokens)
    service = FakeOperationsService()
    overview = FakeGuardOverviewService()
    reviews = FakeIncidentReviewService()
    async with _client(
        service,
        tokens,
        {"admin"},
        FakeOpsSnapshot(),
        overview=overview,
        incident_reviews=reviews,
    ) as client:
        ok = await client.post(
            "/api/debug/guard/admin/overview/incidents/inc-1/review",
            json={
                "assessment_id": "a1",
                "verdict": "correct_alert_needs_improvement",
                "corrections": {
                    "severity": "moderate",
                    "expected_policy_decision": "alert",
                    "evidence_message_ids": ["m2"],
                    "situation_understanding": "banter, not harassment",
                },
                "feedback_text": "Right call, wrong severity",
            },
            cookies={"wls": admin_session},
        )
        duplicate = await client.post(
            "/api/debug/guard/admin/overview/incidents/inc-1/review",
            json={"assessment_id": "a1", "verdict": "correct_alert"},
            cookies={"wls": admin_session},
        )
        missing = await client.post(
            "/api/debug/guard/admin/overview/incidents/inc-404/review",
            json={"assessment_id": "a1", "verdict": "correct_alert"},
            cookies={"wls": admin_session},
        )
        unauthorized = await client.post(
            "/api/debug/guard/admin/overview/incidents/inc-1/review",
            json={"assessment_id": "a1", "verdict": "correct_alert"},
        )
        bad_verdict = await client.post(
            "/api/debug/guard/admin/overview/incidents/inc-1/review",
            json={"assessment_id": "a1", "verdict": "maybe"},
            cookies={"wls": admin_session},
        )
        history = await client.get(
            "/api/debug/guard/admin/overview/incidents/inc-1/review",
            params={"assessment_id": "a1"},
            cookies={"wls": admin_session},
        )
        history_missing_param = await client.get(
            "/api/debug/guard/admin/overview/incidents/inc-1/review",
            cookies={"wls": admin_session},
        )
    async with _client(service, tokens, {"admin"}, FakeOpsSnapshot()) as client:
        unwired = await client.post(
            "/api/debug/guard/admin/overview/incidents/inc-1/review",
            json={"assessment_id": "a1", "verdict": "correct_alert"},
            cookies={"wls": admin_session},
        )

    assert ok.status_code == 200
    assert ok.json()["review"]["verdict"] == "correct_alert_needs_improvement"
    assert ok.json()["candidate"]["source"] == "incident_review"
    assert reviews.review_calls[0]["corrections"] == {
        "severity": "moderate",
        "expected_policy_decision": "alert",
        "evidence_message_ids": ["m2"],
        "situation_understanding": "banter, not harassment",
    }
    assert reviews.review_calls[0]["reviewer_user_id"] == "admin"
    assert duplicate.status_code == 200
    assert missing.status_code == 404
    assert unauthorized.status_code == 401
    assert bad_verdict.status_code == 422
    assert history.status_code == 200
    assert history.json()["history"][0]["verdict"] == "correct_alert"
    assert history_missing_param.status_code == 422
    assert unwired.status_code == 503


def test_guard_overview_page_javascript_parses_when_node_is_available() -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is unavailable")
    script = GUARD_OVERVIEW_PAGE.split("<script>", 1)[1].split("</script>", 1)[0]
    result = subprocess.run(
        [node, "--check", "-"],
        check=False,
        input=script,
        text=True,
        capture_output=True,
    )
    assert result.returncode == 0, result.stderr
    startup = (
        "bindAgreementFilters(()=>{const stats=++statsSeq;loadJudgeAgreement();"
        "loadQualityEstimates(stats)});\n"
        "$('judge-period').onchange=()=>{$('incident-browser').hidden=true;"
        "$('technical-failure-browser').hidden=true;$('incident-detail').hidden=true;"
        "loadAll()};\n"
        "$('quality-guard-select').onchange=()=>{$('quality-version-select').value='';const stats=++statsSeq;loadQualityEstimates(stats)};\n"
        "$('quality-version-select').onchange=()=>{const stats=++statsSeq;loadQualityEstimates(stats)};\n"
        "$('quality-period-select').onchange=()=>{const stats=++statsSeq;"
        "renderPeriodBadges();loadQualityEstimates(stats)};\n"
        "$('candidate-guard-filter').onchange=()=>loadRegressionCandidates();\n"
        "$('candidate-source-filter').onchange=()=>loadRegressionCandidates();\n"
        "$('candidate-status-filter').onchange=()=>loadRegressionCandidates();\n"
        "$('candidate-population-filter').onchange=()=>loadRegressionCandidates();\n"
        "loadAll();\n"
        "setInterval(()=>{if(!state.paused)loadAll()},60000);"
    )
    executable_script = script.replace(startup, "")
    assert executable_script != script
    harness = """
    const elements = new Map();
    const listeners = {};
    globalThis.document = {
      getElementById(id) {
        if (!elements.has(id)) elements.set(id, {
          value: '',
          options: [],
          attrs: {},
          setAttribute(name, value) {this.attrs[name] = value;},
          focus() {},
          scrollIntoView() {},
          closest() {return null;},
        });
        return elements.get(id);
      },
      addEventListener(type, callback) {listeners[type] = callback;},
      querySelector() {return null;},
      querySelectorAll() {return [];},
    };
    globalThis.setInterval = () => 0;
    globalThis.setTimeout = () => 0;
    globalThis.clearTimeout = () => 0;
    """
    render = """
    document.getElementById('judge-period').value = 'all';
    renderCategories({available: true,
      rows: [
        {key: 'bullying', label: 'Bullying', total: 3, cells: {
          security: {supported: true, category: 'bullying', count: 2},
          exposure: {supported: true, category: 'bullying', count: 1},
          newsletter: {supported: false, category: null, count: null}}},
        {key: 'violence', label: 'Violence', total: 1, cells: {
          security: {supported: true, category: 'violence', count: 0},
          exposure: {supported: true, category: 'violence', count: 0},
          newsletter: {supported: true, category: 'extreme_violence', count: 1}}},
        {key: 'unclassified', label: 'Unclassified', total: 0, cells: {
          security: {supported: true, category: 'unclassified', count: 0},
          exposure: {supported: true, category: 'unclassified', count: 0},
          newsletter: {supported: true, category: 'unclassified', count: 0}}},
      ],
      totals: {security: 2, exposure: 1, newsletter: 1, total: 4}});
    const cat = elements.get('category-table').innerHTML;
    if (!cat.includes('data-incident-drill data-window="all" data-alert-type="security" data-category="bullying"')) {
      throw new Error('supported cells must drill down by analyzer + original category + period');
    }
    if (!cat.includes('data-incident-drill data-window="all" data-category-group="bullying"')) {
      throw new Error('row totals must drill down by category group');
    }
    if (!cat.includes('Violence') || !cat.includes('extreme_violence')) {
      throw new Error('presentation rows keep labels and the original category tooltip');
    }
    if (!cat.includes('&#x2014;') && !cat.includes('—')) {
      throw new Error('unsupported analyzer cells must render as an em dash');
    }
    if (cat.includes('data-alert-type="newsletter" data-category="bullying"')) {
      throw new Error('unsupported cells must never be clickable');
    }
    if (!cat.includes('class="count-link zero"')) {
      throw new Error('a supported category with zero incidents must render as 0');
    }
    if (!cat.includes('Unclassified')) {
      throw new Error('Unclassified must be a distinct row');
    }
    // Dynamic category sorting: default Security descending with Exposure,
    // Newsletter then name tie-breakers; Unclassified stays pinned right
    // above the Total row regardless of the active sort.
    const sortedRows = {available: true, rows: [
      {key: 'bullying', label: 'Bullying', total: 6, cells: {
        security: {supported: true, category: 'bullying', count: 1},
        exposure: {supported: true, category: 'bullying', count: 5},
        newsletter: {supported: false, category: null, count: null}}},
      {key: 'coercion', label: 'Coercion', total: 5, cells: {
        security: {supported: true, category: 'coercion', count: 3},
        exposure: {supported: true, category: 'coercion', count: 2},
        newsletter: {supported: false, category: null, count: null}}},
      {key: 'violence', label: 'Violence', total: 4, cells: {
        security: {supported: true, category: 'violence', count: 3},
        exposure: {supported: true, category: 'violence', count: 0},
        newsletter: {supported: true, category: 'extreme_violence', count: 1}}},
      {key: 'scam', label: 'Scams', total: 4, cells: {
        security: {supported: false, category: null, count: null},
        exposure: {supported: false, category: null, count: null},
        newsletter: {supported: true, category: 'scam', count: 4}}},
      {key: 'self_harm', label: 'Self-harm content', total: 2, cells: {
        security: {supported: false, category: null, count: null},
        exposure: {supported: false, category: null, count: null},
        newsletter: {supported: true, category: 'self_harm', count: 2}}},
      {key: 'unclassified', label: 'Unclassified', total: 27, cells: {
        security: {supported: true, category: 'unclassified', count: 9},
        exposure: {supported: true, category: 'unclassified', count: 9},
        newsletter: {supported: true, category: 'unclassified', count: 9}}},
    ], totals: {security: 16, exposure: 16, newsletter: 16, total: 48}};
    const orderOf = (html, labels) => {
      const positions = labels.map(l => html.indexOf('>' + l + '<'));
      if (positions.some(p => p < 0)) {
        throw new Error('missing category row: ' + labels.join(' < '));
      }
      for (let i = 1; i < positions.length; i += 1) {
        if (positions[i - 1] >= positions[i]) {
          throw new Error('category row order mismatch: expected ' + labels.join(' < '));
        }
      }
    };
    const clickSort = column => listeners.click(
      {target: {closest: selector => selector === '[data-category-sort]' ? {dataset: {categorySort: column}} : null}}
    );
    renderCategories(sortedRows);
    let sorted = elements.get('category-table').innerHTML;
    orderOf(sorted, ['Coercion', 'Violence', 'Bullying', 'Scams', 'Self-harm content', 'Unclassified']);
    if (sorted.indexOf('>Unclassified<') >= sorted.indexOf('<b>Total</b>')) {
      throw new Error('Unclassified must stay pinned immediately before the Total row');
    }
    if (!sorted.includes('data-category-sort="security" title="Sort by Security" aria-sort="descending"')) {
      throw new Error('the default sort must be Security descending with a visible indicator');
    }
    if (!sorted.includes('Security<span class="sort-ind" aria-hidden="true">▾') ||
        !sorted.includes('Exposure<span class="sort-ind off"')) {
      throw new Error('only the active sort column may show the direction indicator');
    }
    if (!sorted.includes('>27<') || !sorted.includes('>48<') || !sorted.includes('data-category-group="bullying"')) {
      throw new Error('sorting must not change counts, totals or drill-down attributes');
    }
    state.overviewSnapshot = {sections: {categories: sortedRows}};
    clickSort('exposure');
    sorted = elements.get('category-table').innerHTML;
    orderOf(sorted, ['Bullying', 'Coercion', 'Violence', 'Scams', 'Self-harm content', 'Unclassified']);
    if (!sorted.includes('data-category-sort="exposure" title="Sort by Exposure" aria-sort="descending"')) {
      throw new Error('clicking a new header must switch to that column, descending');
    }
    clickSort('exposure');
    sorted = elements.get('category-table').innerHTML;
    orderOf(sorted, ['Scams', 'Self-harm content', 'Violence', 'Coercion', 'Bullying', 'Unclassified']);
    if (!sorted.includes('data-category-sort="exposure" title="Sort by Exposure" aria-sort="ascending"') ||
        !sorted.includes('Exposure<span class="sort-ind" aria-hidden="true">▴')) {
      throw new Error('clicking the same header again must toggle to ascending');
    }
    clickSort('newsletter');
    sorted = elements.get('category-table').innerHTML;
    orderOf(sorted, ['Scams', 'Self-harm content', 'Violence', 'Coercion', 'Bullying', 'Unclassified']);
    clickSort('total');
    sorted = elements.get('category-table').innerHTML;
    orderOf(sorted, ['Bullying', 'Coercion', 'Violence', 'Scams', 'Self-harm content', 'Unclassified']);
    if (sorted.indexOf('>Unclassified<') >= sorted.indexOf('<b>Total</b>')) {
      throw new Error('Unclassified must stay pinned before the Total row for any sort');
    }
    // Refresh / period change: row order recalculates from the new data
    // while preserving the selected sort (total, descending).
    const refreshedRows = {available: true, rows: [
      {key: 'gambling', label: 'Gambling', total: 3, cells: {
        security: {supported: false, category: null, count: null},
        exposure: {supported: false, category: null, count: null},
        newsletter: {supported: true, category: 'gambling', count: 3}}},
      {key: 'bullying', label: 'Bullying', total: 1, cells: {
        security: {supported: true, category: 'bullying', count: 1},
        exposure: {supported: true, category: 'bullying', count: 0},
        newsletter: {supported: false, category: null, count: null}}},
      {key: 'unclassified', label: 'Unclassified', total: 0, cells: {
        security: {supported: true, category: 'unclassified', count: 0},
        exposure: {supported: true, category: 'unclassified', count: 0},
        newsletter: {supported: true, category: 'unclassified', count: 0}}},
    ], totals: {security: 1, exposure: 0, newsletter: 3, total: 4}};
    state.overviewSnapshot = {sections: {categories: refreshedRows}};
    renderCategories(refreshedRows);
    let refreshed = elements.get('category-table').innerHTML;
    orderOf(refreshed, ['Gambling', 'Bullying', 'Unclassified']);
    if (!refreshed.includes('data-category-sort="total" title="Sort by Total" aria-sort="descending"')) {
      throw new Error('a refresh must preserve the selected sort preference');
    }
    document.getElementById('judge-period').value = '30d';
    renderCategories(refreshedRows);
    refreshed = elements.get('category-table').innerHTML;
    orderOf(refreshed, ['Gambling', 'Bullying', 'Unclassified']);
    if (!refreshed.includes('data-window="30d"')) {
      throw new Error('a period change must re-render drill-downs for the new period');
    }
    document.getElementById('judge-period').value = 'all';
    renderHero(
      {sections: {incidents: {available: true, totals: {period: 4}}, monitoring: {available: true, guard_users: 9, connected_users: 8, disconnected_users: 1}}},
      {sections: {notifications: {available: true, summary: {sent: 7}}}}
    );
    const hero = elements.get('hero-kpis').innerHTML;
    if (!hero.includes('Connected users') || !hero.includes('Incident records detected') || !hero.includes('Parent notifications sent')) {
      throw new Error('hero must show the three product-level metrics');
    }
    if (!hero.includes('>8/9<')) {
      throw new Error('connected users must render connected out of total Guard users');
    }
    if (!hero.includes('class="warn"') || !hero.includes('1 not connected')) {
      throw new Error('a connectivity shortfall must be visually noticeable');
    }
    if (!hero.includes('data-incident-drill') || !hero.includes('data-window="all"')) {
      throw new Error('the incident count must drill down for the selected period');
    }
    if (!hero.includes('>4<') || !hero.includes('>7<')) {
      throw new Error('hero metrics must render their values');
    }
    if (!hero.includes('current') || !hero.includes('all time')) {
      throw new Error('current-state and period metrics must be labeled distinctly');
    }
    renderDetail({sections: {incidents: {available: true, totals: {open: 2, recurrences: 1, re_notified: 1}}}});
    const detail = elements.get('discovery-context').innerHTML;
    if (!detail.includes('Open incidents (current)') || !detail.includes('data-status="open"')) {
      throw new Error('open incidents must stay a current-state drill-down');
    }
    renderQuality({period: 'all', since: '2026-11-14T00:00:00+00:00', population_since: '2026-12-12T03:27:59+00:00', guards: [
      {guard_type: 'security', coverage: {
        assessments: 40, judged_assessments: 33, eligible_pairs: 30, selected: 12, reviewed: 5, pending: 7, expired: 0,
        pre_cutover_selected: 103, insufficient_information_labels: 1, prior_exposure_excluded: 0,
        exclusions_by_reason: {judge_null_correction: 2}, state: 'preliminary',
        strata: [{analyzer_decision: 'true', judge_decision: 'true', census: 2, selected: 2, reviewed: 1, blind_labels: 1}],
        version_mix: [{analyzer_prompt_version: 'baseline-b-v7-binary', judge_prompt_version: 'guard-security-judge-v5', count: 30}],
        sampling_policy_versions: ['stratified-v1:ff=0.05:seed=echo-guard-review-sampling-v1']},
       estimate: {state: 'estimated', assumption: 'Partial review assumption text.', blind_labels: 5, blind_binary_labels: 4,
        analyzer: {precision: {value: 0.9, ci_low: 0.75, ci_high: 0.97}, recall: {value: null, ci_low: null, ci_high: null}, specificity: {value: null, ci_low: null, ci_high: null}, accuracy: {value: null, ci_low: null, ci_high: null}, false_positive_rate: {value: null, ci_low: null, ci_high: null}, false_negative_rate: {value: null, ci_low: null, ci_high: null}, f1: {value: null, ci_low: null, ci_high: null},
          confusion_matrix: {true_positive: {value: 3, ci_low: 2, ci_high: 4}, false_positive: {value: null, ci_low: null, ci_high: null}, false_negative: {value: null, ci_low: null, ci_high: null}, true_negative: {value: null, ci_low: null, ci_high: null}, determinable: {value: null, ci_low: null, ci_high: null}},
          direct_observed: {agreement: 4, disagreement: 1, insufficient: 1, binary_labels: 5}},
        judge: {precision: {value: null, ci_low: null, ci_high: null}, recall: {value: null, ci_low: null, ci_high: null}, specificity: {value: null, ci_low: null, ci_high: null}, accuracy: {value: null, ci_low: null, ci_high: null}, false_positive_rate: {value: null, ci_low: null, ci_high: null}, false_negative_rate: {value: null, ci_low: null, ci_high: null}, f1: {value: null, ci_low: null, ci_high: null},
          confusion_matrix: {true_positive: {value: null, ci_low: null, ci_high: null}, false_positive: {value: null, ci_low: null, ci_high: null}, false_negative: {value: null, ci_low: null, ci_high: null}, true_negative: {value: null, ci_low: null, ci_high: null}, determinable: {value: null, ci_low: null, ci_high: null}},
          direct_observed: {agreement: 3, disagreement: 2, insufficient: 1, binary_labels: 5}},
        insufficient_information: {value: 1, ci_low: 0, ci_high: 3}}}
    ]});
    const quality = elements.get('quality-body').innerHTML;
    if (!quality.includes('Precision') || !quality.includes('Recall')) {
      throw new Error('precision and recall must render');
    }
    if (!quality.includes('90.0%') || !quality.includes('75.0') || !quality.includes('97.0')) {
      throw new Error('the corrected precision estimate with its 95% CI must render');
    }
    if (!quality.includes('N/A')) {
      throw new Error('unavailable metrics (unreviewed cells) must render N/A, never fabricated');
    }
    if (!quality.includes('bounded conversation-window architecture') || !quality.includes('2026-12-12')) {
      throw new Error('the estimated population must be labeled with the architecture restriction');
    }
    if (!quality.includes('103') || !quality.includes('architecture-restricted')) {
      throw new Error('pre-cutover excluded selections must be reported');
    }
    if (!quality.includes('Direct human-reviewed observations') || !quality.includes('corrected estimates')) {
      throw new Error('raw agreement, direct observations and corrected estimates must be distinguished');
    }
    if (!quality.includes('judge_null_correction')) {
      throw new Error('operational exclusions must be reported separately from classification errors');
    }
    if (!quality.includes('Reviewed samples in estimation period') || !quality.includes('>5<')) {
      throw new Error('the number of reviewed samples contributing to the selected estimation period must be displayed');
    }
    if (!quality.includes('Blind labels feeding the estimates')) {
      throw new Error('the blind-label contribution must be displayed next to the reviewed count');
    }
    // The quality estimation period is independent of the dashboard period:
    // the badge follows the section selector, the dashboard badges keep the
    // dashboard selector, and the estimates fetch always uses the section
    // selector — the default matches the review queue population.
    document.getElementById('judge-period').value = '24h';
    document.getElementById('quality-period-select').value = 'all';
    renderPeriodBadges();
    if (elements.get('quality-period').textContent !== 'Since 50-message architecture cutover') {
      throw new Error('the quality badge must show the section estimation period, not the dashboard period');
    }
    if (elements.get('discovery-period').textContent !== 'Last 24 hours') {
      throw new Error('the dashboard badges must keep following the dashboard period');
    }
    renderValue(
      {sections: {feedback: {available: true, helpful: 2, not_helpful: 1, helpful_share: 0.6667, feedback_eligible_sent: 0, feedback_rated: 0, response_rate: null}, latency: {available: true, p50_s: null, p95_s: null, notified_incidents: 0}}},
      {sections: {notifications: {available: true, summary: {sent: 4, scheduled: 1, failed: 0, skipped: 0}}}}
    );
    const value = elements.get('value-body').innerHTML;
    if (!value.includes('Parent notifications sent')) {
      throw new Error('parent-value metrics must render');
    }
    if (value.includes('Helpful feedback') || value.includes('Marked helpful')) {
      throw new Error('parent feedback metrics must NOT duplicate in the value section — they live in the learning section');
    }
    // The centralized learning section (cognitive modes) carries the
    // parent feedback metrics with clickable counts; situation-level and
    // batch-level incident reviews render as SEPARATE groups, and the
    // Gold-candidate chips are population-scoped and clickable.
    renderLearning(
      {sections: {learning: {available: true, human_summary: {reviewed_situations: 3, confirmed_correct: 1, confirmed_false_positives: 1, confirmed_false_negatives: 1, insufficient_information: 0, incident_reviews: 2, incident_alerts_confirmed: 1, incident_false_positives: 1, units_with_stage_corrections: 2, by_source: {cognitive_judge: 2, incident_review: 1}}, stage_corrections: [{stage: 'identity', situations: 1, corrections: 1}, {stage: 'severity', situations: 1, corrections: 2}]}, feedback: {available: true, helpful: 2, not_helpful: 1, helpful_share: 0.6667, feedback_eligible_sent: 0, feedback_rated: 0, response_rate: null}}},
      {sections: {}}
    );
    state.candidateSummary = {by_population: {current: {awaiting_approval: 2, approved: 1}, legacy: {awaiting_approval: 1, approved: 0}}};
    renderLearning(
      {sections: {learning: {available: true, human_summary: {reviewed_situations: 3, confirmed_correct: 1, confirmed_false_positives: 1, confirmed_false_negatives: 1, insufficient_information: 0, incident_reviews: 2, incident_alerts_confirmed: 1, incident_false_positives: 1, units_with_stage_corrections: 2, by_source: {cognitive_judge: 2, incident_review: 1}}, stage_corrections: [{stage: 'identity', situations: 1, corrections: 1}, {stage: 'severity', situations: 1, corrections: 2}]}, feedback: {available: true, helpful: 2, not_helpful: 1, helpful_share: 0.6667, feedback_eligible_sent: 0, feedback_rated: 0, response_rate: null}}},
      {sections: {}}
    );
    const learning = elements.get('learning-body').innerHTML;
    if (!learning.includes('Human Reviews') || !learning.includes('Reviewed situations')) {
      throw new Error('the human reviews subsection must render');
    }
    if (!learning.includes('batch-level') || !learning.includes('Incident reviews (batch)') || !learning.includes('Incident alerts confirmed')) {
      throw new Error('batch-level incident reviews must render as a separate group');
    }
    if (!learning.includes('data-hf-level="situation"') || !learning.includes('data-hf-level="incident"')) {
      throw new Error('situation-level and batch-level chips must drill down separately');
    }
    if (!learning.includes('current analyzers') || !learning.includes('data-gold-candidate-drill')) {
      throw new Error('the Gold-candidate chips must be population-scoped and clickable');
    }
    if (!learning.includes('Learning by cognitive stage') || !learning.includes('Identity') || !learning.includes('Severity')) {
      throw new Error('the stage subsection must render every stage');
    }
    if (!learning.includes('Helpful feedback') || !learning.includes('Not-helpful feedback')) {
      throw new Error('the parent feedback subsection must render the moved metrics');
    }
    if (!learning.includes('66.7%') || !learning.includes('Marked helpful')) {
      throw new Error('helpful share must render as a percentage of submitted ratings');
    }
    if (!learning.includes('response rate') || !learning.includes('N/A')) {
      throw new Error('zero-denominator response rate must be N/A');
    }
    if (!learning.includes('data-human-feedback-drill') || !learning.includes('data-parent-feedback-drill')) {
      throw new Error('the learning counts must be clickable drill-downs');
    }
    // The learning drill-downs preserve the selected reporting period and
    // open the shared investigation surfaces.
    document.getElementById('judge-period').value = '7d';
    let learningRequest;
    globalThis.fetch = async url => {
      learningRequest = new URL(String(url), 'https://example.com');
      return {ok: true, json: async () => ({
        total_matching: 1, window: '7d', next_cursor: null,
        items: [{kind: 'situation', unit_id: 'a1:S1', source: 'cognitive_judge',
                 reviewed_at: '2026-12-14T11:00:00Z', reviewer_user_id: 'admin',
                 child_name: 'Shay', verdict: 'both_incorrect',
                 classification: 'confirmed_false_positive',
                 analyzer_decision: 'alert', judge_decision: 'no_alert',
                 human_decision: 'no_alert', stage_corrections: null,
                 evaluation_id: 'eval-1', incident_id: null,
                 assessment_id: 'a1', situation_key: 'S1'}],
      })};
    };
    await loadHumanFeedback({classification: 'confirmed_false_positive', window: '7d'});
    if (!String(learningRequest).includes('/api/debug/guard/admin/overview/human-feedback?')) {
      throw new Error('the learning chips must drill into the human-feedback listing');
    }
    if (learningRequest.searchParams.get('window') !== '7d' ||
        learningRequest.searchParams.get('classification') !== 'confirmed_false_positive') {
      throw new Error('the learning drill-down must preserve the reporting period and classification');
    }
    const humanList = elements.get('human-feedback-list').innerHTML;
    if (!humanList.includes('data-judge-evaluation-id="eval-1"')) {
      throw new Error('situation units must open the shared Cognitive Judge investigation panel');
    }
    let parentRequest;
    globalThis.fetch = async url => {
      parentRequest = new URL(String(url), 'https://example.com');
      return {ok: true, json: async () => ({
        total_matching: 1, window: '7d', next_cursor: null,
        items: [{notification_action_id: 'action-1', guardian_user_id: 'g1',
                 child_user_id: 'c1', guard_type: 'security', assessment_id: 'a1',
                 rating: 'not_helpful', created_at: '2026-12-14T11:00:00Z',
                 guardian_name: 'Parent', child_name: 'Shay', incident_id: 'inc-1'}],
      })};
    };
    await loadParentFeedback({rating: 'not_helpful', window: '7d'});
    if (!String(parentRequest).includes('/api/debug/guard/admin/overview/parent-feedback?')) {
      throw new Error('the parent feedback counts must drill into the parent-feedback listing');
    }
    if (parentRequest.searchParams.get('rating') !== 'not_helpful' ||
        parentRequest.searchParams.get('window') !== '7d') {
      throw new Error('the parent drill-down must preserve the rating filter and the reporting period');
    }
    const parentList = elements.get('parent-feedback-list').innerHTML;
    if (!parentList.includes('data-incident-id="inc-1"')) {
      throw new Error('parent feedback records must navigate to the incident investigation');
    }
    // Opening an investigation from a parent feedback record (or a
    // reviewed incident unit) selects the EXACT associated assessment —
    // never the default first one — in the operator review form.
    let detailRequest;
    globalThis.fetch = async url => {
      detailRequest = new URL(String(url), 'https://example.com');
      return {ok: true, json: async () => ({
        incident: {id: 'inc-1', alert_type: 'security', child_name: 'Shay', chat_id: 'c@c.us',
                   summary: 's', created_at: '2026-12-14T10:00:00Z', last_seen_at: '2026-12-14T10:00:00Z',
                   closed_at: null, related_incident_id: null, notification_version: 1, open: true,
                   child_user_id: 'child-1', severity_summary: 's', category: 'bullying'},
        assessments: [
          {id: 'a-first', created_at: '2026-12-14T10:00:00Z', summary: 'first', reason: 'r',
           window_start: '2026-12-14T09:00:00Z', window_end: '2026-12-14T10:00:00Z',
           model: 'gpt-6-luna', analyzer_version: '2026-12-21.1', prompt_version: 'p',
           cognitive_status: 'ready', cognitive_policy_decision: 'alert',
           evidence_count: 1, input_count: 2, input_message_ids: ['m1', 'm2'], evidence_message_ids: ['m2']},
          {id: 'a-rated', created_at: '2026-12-14T10:30:00Z', summary: 'rated', reason: 'r',
           window_start: '2026-12-14T09:00:00Z', window_end: '2026-12-14T10:30:00Z',
           model: 'gpt-6-luna', analyzer_version: '2026-12-21.1', prompt_version: 'p',
           cognitive_status: 'ready', cognitive_policy_decision: 'alert',
           evidence_count: 1, input_count: 2, input_message_ids: ['m1', 'm2'], evidence_message_ids: ['m2']},
        ],
        messages: [], messages_truncated: false, notifications: [], related_incidents: [],
        reviews: [], cognitive_judgments: [], notes: '',
      })};
    };
    await loadIncidentDetail('inc-1', 'a-rated');
    if (!String(detailRequest).includes('/overview/incidents/inc-1')) {
      throw new Error('the parent feedback drill-down must open the incident detail');
    }
    const reviewForm = elements.get('incident-review-form').innerHTML;
    if (!reviewForm.includes('value="a-rated" selected')) {
      throw new Error('the investigation from parent feedback must select the EXACT rated assessment in the review form');
    }
    if (reviewForm.includes('value="a-first" selected')) {
      throw new Error('the default first assessment must not be selected when a focus assessment exists');
    }
    // Without a focus, the first assessment remains the default.
    await loadIncidentDetail('inc-1', null);
    const reviewForm2 = elements.get('incident-review-form').innerHTML;
    if (!reviewForm2.includes('value="a-first" selected')) {
      throw new Error('without a focus assessment the default selection applies');
    }
    // The Gold-candidate chips scope the candidate table to the
    // current analyzer population with the chip's status — the same
    // API filters, so the count matches the table exactly.
    document.getElementById('candidate-guard-filter').value = '';
    document.getElementById('candidate-source-filter').value = '';
    document.getElementById('candidate-status-filter').value = '';
    document.getElementById('candidate-population-filter').value = '';
    let candidateRequest;
    globalThis.fetch = async url => {
      candidateRequest = new URL(String(url), 'https://example.com');
      return {ok: true, json: async () => ({
        summary: {by_population: {current: {awaiting_approval: 2, approved: 1}}},
        items: [], next_cursor: null, gold_source: {}, total_matching: 2,
      })};
    };
    listeners.click({target: {closest: selector => selector === '[data-gold-candidate-drill]' ? {dataset: {status: 'awaiting_approval', population: 'current'}} : null}});
    for (let flush = 0; flush < 20; flush++) await Promise.resolve();
    if (!String(candidateRequest).includes('/api/debug/guard/admin/regression-candidates?')) {
      throw new Error('the Gold-candidate chips must drill into the candidate table');
    }
    if (candidateRequest.searchParams.get('population') !== 'current' ||
        candidateRequest.searchParams.get('status') !== 'awaiting_approval') {
      throw new Error('the Gold-candidate chips must apply the current-population and status filters');
    }
    if (document.getElementById('candidate-population-filter').value !== 'current' ||
        document.getElementById('candidate-status-filter').value !== 'awaiting_approval') {
      throw new Error('the Gold-candidate chips must update the visible candidate filters');
    }
    document.getElementById('judge-period').value = 'all';
    renderValue(
      {sections: {feedback: {available: false}, latency: {available: false}}},
      {sections: {}}
    );
    const value2 = elements.get('value-body').innerHTML;
    if (!value2.includes('N/A') || value2.includes('100.0%')) {
      throw new Error('unavailable feedback must render N/A, never a fabricated percentage');
    }
    renderEconomics(
      {sections: {monitoring: {available: true, guard_users: 2, connected_users: 2}}},
      {sections: {
        ai_costs: {available: true, monitored_users: 2, overview: {total_cost_usd: 1.5},
          cost_per_monitored_user_usd: 0.91,
          calendar: {month_to_date: {guard_cost_per_active_child_usd: 0.003, active_guard_children: 2}},
          guard_user_economics: {
            children: 2, child_days: 14, unknown_cost_calls: 1,
            projected_pipeline_monthly_per_child_usd: 0.004,
            projected_total_monthly_per_child_usd: 0.006, unattributed_cost: 0.002
          }},
        overview: {available: true, monitored_users: 2, connected_users: 2},
      }, health: {status: 'healthy', issues: []}}
    );
    const economics = elements.get('economics-body').innerHTML;
    if (!economics.includes('/debug/guard/admin')) {
      throw new Error('efficiency section must link to the Operations Center');
    }
    if (economics.includes('NaN')) {
      throw new Error('currency rendering must never produce NaN');
    }
    if (!economics.includes('$1.50') || !economics.includes('$0.0040') ||
        !economics.includes('$0.0060') || !economics.includes('$0.0030') ||
        !economics.includes('$0.0020')) {
      throw new Error('currency values must render as formatted USD with small-value precision');
    }
    if (!economics.includes('Projected monthly Guard AI cost per teenager</span><strong>$0.0060</strong>') ||
        !economics.includes('Projected monthly Guard pipeline cost per teenager</span><strong>$0.0040</strong>') ||
        !economics.includes('Guard pipeline cost per attributed account — month to date</span><strong>$0.0030</strong>') ||
        !economics.includes('Unattributed Guard and media cost — last 7 days</span><strong>$0.0020</strong>') ||
        !economics.includes('14 child-days') || !economics.includes('incomplete pricing') ||
        economics.includes('$0.91')) {
      throw new Error('Guard projections must use the new cohort fields and distinguish MTD, media and incomplete pricing');
    }
    if (!economics.includes('Operational issues') || !economics.includes('None')) {
      throw new Error('a healthy state must render when no issues exist and health data is available');
    }
    if (!economics.includes('Current monitoring health') || !economics.includes('2 of 2 connected')) {
      throw new Error('current monitoring health must render');
    }
    renderEconomics(
      {sections: {}},
      {sections: {
        ai_costs: {available: false}, overview: {available: false},
      }}
    );
    const economics2 = elements.get('economics-body').innerHTML;
    if (!economics2.includes('unavailable')) {
      throw new Error('missing health information must not report the system as healthy');
    }
    renderEconomics(
      {sections: {monitoring: {available: true, guard_users: 2, connected_users: 1}}},
      {sections: {ai_costs: {available: true, monitored_users: 2, overview: {total_cost_usd: 1.5}, cost_per_monitored_user_usd: 0.75}, overview: {available: true, monitored_users: 2, connected_users: 1}}, health: {status: 'warning', issues: [{severity: 'warning', category: 'inbox_backlog_aging', subsystem: 'ingestion', message: 'WAHA inbox backlog oldest message is 2h old.'}]}}
    );
    const economics3 = elements.get('economics-body').innerHTML;
    if (economics3.includes('$0.75') ||
        !economics3.includes('Projected monthly Guard AI cost per teenager</span><strong><span class="na">N/A</span></strong>')) {
      throw new Error('missing projection telemetry must not fall back to the old all-account ratio');
    }
    if (!economics3.includes('1 issues require attention') && !economics3.includes('1</strong>')) {
      throw new Error('existing issues must render as a concise warning');
    }
    // Agreement matrices: shared implementation renders all three guards
    // side by side with an unchanged guard filter.
    renderJudgeAgreement({period: 'all', matrices: {
      security: {total: 4, population: 5, cells: [{analyzer_decision: 'true', judge_decision: 'true', count: 2, percent: 0.5, sample_selected: 1, sample_reviewed: 1}]},
      exposure: {total: 0, population: 0, cells: []},
      newsletter: {total: 0, population: 0, cells: []},
    }});
    const agreement = elements.get('judge-agreement').innerHTML;
    if ((agreement.match(/class="agreement-matrix"/g) || []).length !== 3) {
      throw new Error('all three agreement matrices must render side by side');
    }
    if (!agreement.includes('disagreement')) {
      throw new Error('disagreement cells must stay visually distinctive');
    }
    state.opsSnapshot = {sections: {notifications: {summary: {sent: 5}}}};
    (async () => {
      // A non-empty matrix drill-down uses the shared table options contract.
      document.getElementById('judge-period').value = '24h';
      let judgeRequest;
      globalThis.fetch = async url => {
        judgeRequest = new URL(String(url), 'https://example.com');
        return {ok: true, json: async () => ({items: [{
          evaluation_id: 'eval-1', assessment_id: 'assessment-1',
          guard_type: 'exposure', analyzer_decision: 'false', judge_decision: 'true',
          verdict: 'incorrect', status: 'completed', failure_categories: [],
          created_at: '2026-12-14T10:00:00Z'
        }], next_cursor: null})};
      };
      await loadJudgeEvaluations({guard_type: 'exposure', analyzer_decision: 'false', judge_decision: 'true'});
      const judgeList = elements.get('judge-evaluation-list').innerHTML;
      if (!judgeList.includes('data-judge-evaluation-id="eval-1"') || !judgeList.includes('assessment-1')) {
        throw new Error('matrix drill-down must render returned evaluation rows');
      }
      if (judgeRequest.searchParams.get('period') !== '24h' ||
          judgeRequest.searchParams.get('guard_type') !== 'exposure' ||
          judgeRequest.searchParams.get('analyzer_decision') !== 'false' ||
          judgeRequest.searchParams.get('judge_decision') !== 'true') {
        throw new Error('matrix drill-down must preserve the selected filters');
      }
      // Quality estimates are fetched with the SECTION estimation period —
      // the default is the review-queue population (since the architecture
      // cutover), a dashboard period change never leaks into them, and
      // changing the section selector re-fetches with the new period.
      document.getElementById('judge-period').value = '24h';
      document.getElementById('quality-period-select').value = 'all';
      let qualityRequest;
      globalThis.fetch = async url => {
        qualityRequest = new URL(String(url), 'https://example.com');
        return {ok: true, json: async () => ({guards: []})};
      };
      await loadQualityEstimates(++statsSeq);
      if (!String(qualityRequest).includes('/api/debug/guard/admin/quality-estimates?period=all')) {
        throw new Error('quality estimates must default to the review-queue population (since the architecture cutover)');
      }
      document.getElementById('quality-period-select').value = '7d';
      await loadQualityEstimates(++statsSeq);
      if (qualityRequest.searchParams.get('period') !== '7d') {
        throw new Error('changing the estimation period must re-fetch the quality estimates for it');
      }
      document.getElementById('judge-period').value = 'all';
      let requests = [];
      let page = 0;
      globalThis.fetch = async url => {
        requests.push(String(url));
        if (String(url).includes('/overview/incidents')) {
          page += 1;
          const items = page === 1 ? [
            {id: 'inc-1', alert_type: 'security', category: 'bullying', child_name: 'Shay', created_at: '2026-12-14T10:00:00Z',
             last_seen_at: '2026-12-14T10:00:00Z', closed_at: null, related_incident_id: null,
             notification_version: 1, assessment_count: 2, evidence_count: 3, summary: 's'},
            {id: 'inc-2', alert_type: 'security', category: null, child_name: 'Shay', created_at: '2026-12-14T09:00:00Z',
             last_seen_at: '2026-12-14T09:00:00Z', closed_at: null, related_incident_id: null,
             notification_version: 1, assessment_count: 1, evidence_count: 1, summary: 's'}
          ] : [
            {id: 'inc-3', alert_type: 'security', category: null, child_name: 'Shay', created_at: '2026-12-14T08:00:00Z',
             last_seen_at: '2026-12-14T08:00:00Z', closed_at: null, related_incident_id: null,
             notification_version: 1, assessment_count: 1, evidence_count: 1, summary: 's'}
          ];
          return {ok: true, json: async () => ({window: 'all', alert_type: 'security', category: 'bullying', total_matching: 3, next_cursor: page === 1 ? {created_at: '2026-12-14T09:00:00Z', id: 'inc-2'} : null, items})};
        }
        if (String(url).includes('judge-agreement')) {
          return {ok: true, json: async () => ({period: 'all', matrices: {}})};
        }
        throw new Error('unexpected fetch ' + url);
      };
      // Drill-down with pagination: two pages, cursor params on the second.
      await loadIncidents({alert_type: 'security', category: 'bullying', window: 'all'});
      if (!requests[0].includes('category=bullying')) {
        throw new Error('category drill-down must pass the original category to the API');
      }
      const title = elements.get('incident-title').textContent;
      if (!title.includes('category: bullying')) {
        throw new Error('the drill-down title must state the category filter');
      }
      const listHtml = elements.get('incident-list').innerHTML;
      if (!listHtml.includes('Unclassified')) {
        throw new Error('null-category rows must render as Unclassified in the drill-down');
      }
      if (elements.get('incident-more').hidden) {
        throw new Error('load-more must be visible when a next page exists');
      }
      if (!listHtml.includes('inc-2') || listHtml.includes('inc-3')) {
        throw new Error('first page must render only its items');
      }
      await loadIncidents(null, true);
      if (!requests[1].includes('before_created_at=') || !requests[1].includes('before_id=inc-2')) {
        throw new Error('load-more must request the next page by cursor');
      }
      const list = elements.get('incident-list').innerHTML;
      if (!list.includes('inc-3') || !list.includes('inc-2')) {
        throw new Error('second page must append to the loaded items');
      }
      if (!elements.get('incident-more').hidden) {
        throw new Error('load-more must hide when no further page exists');
      }
      if (!elements.get('incident-meta').textContent.includes('showing 3')) {
        throw new Error('meta must report the number of shown items');
      }
      // Click wiring: a category-group cell opens the group drill-down.
      const drillElement = {dataset: {alertType: null, category: null, categoryGroup: 'violence', window: '7d', status: null}};
      listeners.click({target: {closest: (selector) => selector === '[data-incident-drill]' ? drillElement : null}});
      for (let flush = 0; flush < 10; flush++) await Promise.resolve();
      if (!requests[2].includes('category_group=violence') || !requests[2].includes('window=7d')) {
        throw new Error('group cells must drill down preserving the group and selected period');
      }
      // Stale-response guard: an agreement response for a foreign period is
      // discarded instead of rendering over the current one.
      document.getElementById('judge-agreement');
      elements.get('judge-agreement').innerHTML = 'current-period-matrices';
      globalThis.fetch = async () => ({ok: true, json: async () => ({period: 'today', matrices: {}})});
      await loadJudgeAgreement();
      if (elements.get('judge-agreement').innerHTML !== 'current-period-matrices') {
        throw new Error('stale agreement response must be discarded');
      }
      // Stale-response guard: a superseded incident drill-down response is
      // discarded instead of rendering over the newer one.
      globalThis.fetch = async url => {
        if (String(url).includes('alert_type=security')) {
          return {ok: true, json: async () => ({window: 'all', alert_type: 'security', total_matching: 99, next_cursor: null, items: [{id: 'stale-inc', alert_type: 'security', created_at: '2026-12-14T07:00:00Z', last_seen_at: '2026-12-14T07:00:00Z', summary: 's'}]})};
        }
        return {ok: true, json: async () => ({window: 'all', alert_type: 'exposure', total_matching: 1, next_cursor: null, items: [{id: 'fresh-inc', alert_type: 'exposure', created_at: '2026-12-14T06:00:00Z', last_seen_at: '2026-12-14T06:00:00Z', summary: 's'}]})};
      };
      const staleLoad = loadIncidents({alert_type: 'security', window: 'all'});
      await loadIncidents({alert_type: 'exposure', window: 'all'});
      await staleLoad;
      if (elements.get('incident-list').innerHTML.includes('stale-inc')) {
        throw new Error('stale incident response must be discarded');
      }
      if (!elements.get('incident-list').innerHTML.includes('fresh-inc')) {
        throw new Error('the newest incident response must win');
      }
      // Technical-failure drill-down: the terminal / pending chips open the
      // failure browser, the filter and window ride along, pagination uses
      // the (last_failed_at, logical_ref) keyset, and the count the chip
      // showed equals the total_matching the browser reports.
      const failureRequests = [];
      let failurePage = 0;
      globalThis.fetch = async url => {
        if (!String(url).includes('technical-failures')) {
          return {ok: true, json: async () => ({})};
        }
        failureRequests.push(String(url));
        failurePage += 1;
        return {ok: true, json: async () => ({
          window: '24h', status: 'terminal', total_matching: 2,
          next_cursor: failurePage === 1 ? {last_failed_at: '2026-12-14T09:00:00Z', logical_ref: 'guard_cognitive:c1:chat-1'} : null,
          items: [
            {logical_ref: 'guard_cognitive:c1:chat-' + failurePage, child_user_id: 'c1', chat_id: 'chat-' + failurePage + '@c.us',
             child_name: 'Shay', status: 'terminal', failed_attempts: 2, last_failed_at: '2026-12-14T10:00:00Z',
             retry_scheduled_at: null, retry_reason: null, last_failure_code: 'ProviderError'},
          ],
        })};
      };
      await loadTechnicalFailures({window: '24h', status: 'terminal'});
      if (!failureRequests[0].includes('status=terminal') || !failureRequests[0].includes('window=24h')) {
        throw new Error('the failure drill-down must pass its status filter and window to the API');
      }
      if (elements.get('technical-failure-browser').hidden) {
        throw new Error('the failure drill-down must open the failure browser');
      }
      const failureList = elements.get('failure-list').innerHTML;
      if (!failureList.includes('chat-1@c.us') || !failureList.includes('terminal') || !failureList.includes('ProviderError')) {
        throw new Error('failure rows must render the operation, status and failure code');
      }
      if (!elements.get('failure-meta').textContent.includes('2 unresolved technical failure(s)')) {
        throw new Error('the failure browser must report the matching count behind the chip');
      }
      if (elements.get('failure-more').hidden) {
        throw new Error('failure load-more must be visible when a next page exists');
      }
      await loadTechnicalFailures(null, true);
      if (!failureRequests[1].includes('before_last_failed_at=') || !failureRequests[1].includes('before_ref=guard_cognitive%3Ac1%3Achat-1')) {
        throw new Error('failure load-more must request the next page by cursor');
      }
      // Stale-response guard: a superseded failure drill-down response is
      // discarded instead of rendering over the newer one.
      globalThis.fetch = async url => {
        if (!String(url).includes('technical-failures')) {
          return {ok: true, json: async () => ({})};
        }
        if (String(url).includes('status=pending')) {
          return {ok: true, json: async () => ({window: '24h', status: 'pending', total_matching: 1, next_cursor: null, items: [
            {logical_ref: 'guard_cognitive:c2:pending-chat', child_user_id: 'c2', chat_id: 'pending-chat@g.us', child_name: 'Noa',
             status: 'pending', failed_attempts: 1, last_failed_at: '2026-12-14T08:00:00Z',
             retry_scheduled_at: '2026-12-14T12:05:00Z', retry_reason: 'analysis_failure_backoff', last_failure_code: 'DeadlineExceeded'}]})};
        }
        return {ok: true, json: async () => ({window: '24h', status: 'terminal', total_matching: 99, next_cursor: null, items: [
          {logical_ref: 'guard_cognitive:c1:stale-chat', child_user_id: 'c1', chat_id: 'stale-chat@c.us', child_name: 'Shay',
           status: 'terminal', failed_attempts: 5, last_failed_at: '2026-12-14T07:00:00Z',
           retry_scheduled_at: null, retry_reason: null, last_failure_code: 'StaleError'}]})};
      };
      const staleFailures = loadTechnicalFailures({window: '24h', status: 'terminal'});
      await loadTechnicalFailures({window: '24h', status: 'pending'});
      await staleFailures;
      if (elements.get('failure-list').innerHTML.includes('stale-chat')) {
        throw new Error('stale failure response must be discarded');
      }
      if (!elements.get('failure-list').innerHTML.includes('pending-chat')) {
        throw new Error('the newest failure response must win');
      }
      if (!elements.get('failure-list').innerHTML.includes('pending retry')) {
        throw new Error('pending rows must render their status distinctly from terminal ones');
      }
      // Incident detail: every incident row is clickable and opens the
      // stored conversation (evidence highlighted), the analyzer
      // reasoning with detected harms, and the parent notification;
      // closing the panel keeps the incident list and period intact.
      globalThis.fetch = async url => {
        if (String(url).includes('overview/incidents?')) {
          return {ok: true, json: async () => ({window: '24h', alert_type: null, category: null,
            category_group: null, status: null, total_matching: 1, next_cursor: null,
            items: [{id: 'inc-1', alert_type: 'security', category: 'bullying', child_user_id: 'c1',
              chat_id: 'chat-1@c.us', child_name: 'Shay', summary: 's', severity_summary: 's',
              created_at: '2026-12-14T10:00:00Z', last_seen_at: '2026-12-14T11:00:00Z', closed_at: null,
              related_incident_id: null, notification_version: 1, assessment_count: 1, evidence_count: 1}]})};
        }
        if (String(url).includes('/overview/incidents/inc-1')) {
          return {ok: true, json: async () => ({
            available: true,
            incident: {id: 'inc-1', alert_type: 'security', category: 'bullying', child_user_id: 'c1',
              chat_id: 'chat-1@c.us', child_name: 'Shay', chat_name: 'Best friends', summary: 'Bullying detected',
              severity_summary: 's', created_at: '2026-12-14T10:00:00Z', last_seen_at: '2026-12-14T11:00:00Z',
              closed_at: null, related_incident_id: null, notification_version: 1, open: true},
            assessments: [{id: 'a1', created_at: '2026-12-14T10:20:00Z', parent_should_know: true, child_role: 'target',
              category: 'bullying', summary: 'Bullying messages detected', reason: 'Repeated insults',
              window_start: '2026-12-14T09:00:00Z', window_end: '2026-12-14T10:00:00Z', model: 'gpt-6-luna',
              prompt_version: 'cognitive-v1-hebrew-draft', cognitive_status: 'ready', cognitive_policy_decision: 'alert',
              evidence_message_ids: ['m2'], input_message_ids: ['m1', 'm2'], evidence_count: 1, input_count: 2,
              cognitive_harms: [{harm_id: 'H1', severity: 'high', likelihood: 'evident'}]}],
            messages: [
              {id: 'm1', sender_name: 'Peer', sender_id: 'p1', direction: 'inbound', timestamp: '2026-12-14T09:10:00Z',
               created_at: '2026-12-14T09:10:05Z', message_type: 'text', text: 'context message'},
              {id: 'm2', sender_name: 'Peer', sender_id: 'p1', direction: 'inbound', timestamp: '2026-12-14T09:20:00Z',
               created_at: '2026-12-14T09:20:05Z', message_type: 'text', text: 'evidence message', evidence: true},
            ],
            messages_truncated: false,
            notifications: [{id: 'act-1', guardian_user_id: 'g1', status: 'succeeded',
              execute_at_utc: '2026-12-14T10:30:00Z', executed_at: '2026-12-14T10:30:05Z', created_at: '2026-12-14T10:25:00Z',
              error: null, kind: 'guard_parent_attention', template_name: 'guard_parent_attention', template_language: 'he',
              template_body_params: ['Shay', 'Bullying messages detected'], provider_message_id: 'wamid.XYZ'}],
            related_incidents: [],
            reviews: [{id: 'review-1', assessment_id: 'a1', verdict: 'correct_alert_needs_improvement',
              ground_truth: {decision: true, category: 'bullying', child_role: null, source: 'incident_review'},
              corrections: {severity: 'high'}, feedback_text: 'prior feedback', reviewer_user_id: 'admin',
              reviewed_at: '2026-12-14T11:30:00Z', history_events: 1}],
            notes: 'stored rows',
          })};
        }
        return {ok: true, json: async () => ({})};
      };
      await loadIncidents({window: '24h'});
      const incidentRows = elements.get('incident-list').innerHTML;
      if (!incidentRows.includes('data-incident-id="inc-1"') || !incidentRows.includes('class="clickable"')) {
        throw new Error('every incident row must be clickable with its incident id');
      }
      // Simulate a row click through the delegated document handler.
      listeners.click({target: {closest: selector => selector === '[data-incident-id]'
        ? {dataset: {incidentId: 'inc-1'}} : null}});
      for (let flush = 0; flush < 20; flush++) await Promise.resolve();
      if (elements.get('incident-detail').hidden) {
        throw new Error('clicking an incident row must open the detail panel');
      }
      const detailHtml = elements.get('incident-detail-body').innerHTML;
      if (!detailHtml.includes('context message') || !detailHtml.includes('evidence message')) {
        throw new Error('the detail must render the stored conversation messages');
      }
      if (!detailHtml.includes('imsg evidence') || !detailHtml.includes('<b>Evidence</b>')) {
        throw new Error('evidence messages must be highlighted distinctly from context');
      }
      if (!detailHtml.includes('Bullying messages detected') || !detailHtml.includes('Repeated insults')
          || !detailHtml.includes('H1') || !detailHtml.includes('high')) {
        throw new Error('the analyzer reasoning and detected harms must render');
      }
      if (!detailHtml.includes('guard_parent_attention') || !detailHtml.includes('wamid.XYZ')
          || !detailHtml.includes('Bullying messages detected')) {
        throw new Error('the parent notification and its rendered copy must render');
      }
      // Closing the panel keeps the incident list and the period intact.
      listeners.click({target: {closest: selector => selector === '#incident-detail-close'
        ? {} : null}});
      if (!elements.get('incident-detail').hidden) {
        throw new Error('closing the detail panel must hide it');
      }
      if (!elements.get('incident-list').innerHTML.includes('data-incident-id="inc-1"')) {
        throw new Error('closing the detail panel must preserve the incident list');
      }
      if (elements.get('incident-title').textContent !== 'Incidents · 24h') {
        throw new Error('closing the detail panel must preserve the incident list period');
      }
      // Operator review form: prefilled from the existing review, submit
      // posts the structured corrections, and the synchronous candidate
      // outcome renders; the review history loads on demand.
      let reviewPosted = null;
      globalThis.fetch = async (url, options) => {
        const target = String(url);
        if (target.includes('/overview/incidents/inc-1/review') && options && options.method === 'POST') {
          reviewPosted = JSON.parse(options.body);
          return {ok: true, json: async () => ({available: true,
            review: {id: 'review-2', verdict: reviewPosted.verdict, ground_truth: {decision: true, source: 'incident_review'},
              corrections: reviewPosted.corrections, feedback_text: reviewPosted.feedback_text,
              reviewer_user_id: 'admin', reviewed_at: '2026-12-14T12:31:00Z'},
            candidate: {status: 'awaiting_approval', source: 'incident_review'}})};
        }
        if (target.includes('/overview/incidents/inc-1/review')) {
          return {ok: true, json: async () => ({available: true, latest: {verdict: 'correct_alert'},
            history: [{verdict: 'correct_alert_needs_improvement', created_at: '2026-12-14T11:30:00Z',
              reviewer_user_id: 'admin', feedback_text: 'prior feedback'}]})};
        }
        if (target.includes('/overview/incidents/inc-1')) {
          return {ok: true, json: async () => ({available: true,
            incident: {id: 'inc-1', alert_type: 'security', category: 'bullying', child_user_id: 'c1',
              chat_id: 'chat-1@c.us', child_name: 'Shay', chat_name: 'Best friends', summary: 'Bullying detected',
              created_at: '2026-12-14T10:00:00Z', last_seen_at: '2026-12-14T11:00:00Z', closed_at: null,
              related_incident_id: null, notification_version: 1, open: true},
            assessments: [{id: 'a1', created_at: '2026-12-14T10:20:00Z', parent_should_know: true, child_role: 'target',
              category: 'bullying', summary: 'Bullying messages detected', reason: 'Repeated insults',
              window_start: '2026-12-14T09:00:00Z', window_end: '2026-12-14T10:00:00Z', model: 'gpt-6-luna',
              analyzer_version: '2026-12-21.1', prompt_version: 'cognitive-v1-hebrew-draft', cognitive_status: 'ready',
              cognitive_policy_decision: 'alert', evidence_message_ids: ['m2'], input_message_ids: ['m1', 'm2'],
              evidence_count: 1, input_count: 2,
              cognitive_harms: [{harm_id: 'H1', severity: 'high', likelihood: 'evident'}]}],
            messages: [
              {id: 'm1', sender_name: 'Peer', sender_id: 'p1', direction: 'inbound', timestamp: '2026-12-14T09:10:00Z',
               created_at: '2026-12-14T09:10:05Z', message_type: 'text', text: 'context message'},
              {id: 'm2', sender_name: 'Peer', sender_id: 'p1', direction: 'inbound', timestamp: '2026-12-14T09:20:00Z',
               created_at: '2026-12-14T09:20:05Z', message_type: 'text', text: 'evidence message', evidence: true},
            ],
            messages_truncated: false, notifications: [], related_incidents: [],
            reviews: [{id: 'review-1', assessment_id: 'a1', verdict: 'correct_alert_needs_improvement',
              ground_truth: {decision: true, category: 'bullying', child_role: null, source: 'incident_review'},
              corrections: {severity: 'high'}, feedback_text: 'prior feedback', reviewer_user_id: 'admin',
              reviewed_at: '2026-12-14T11:30:00Z', history_events: 1}],
            notes: 'stored rows'})};
        }
        return {ok: true, json: async () => ({})};
      };
      await loadIncidentDetail('inc-1');
      const formHtml = elements.get('incident-review-form').innerHTML;
      if (!formHtml.includes('review-verdict') || !formHtml.includes('Assessment under review')
          || !formHtml.includes('review-category') || !formHtml.includes('review-severity')
          || !formHtml.includes('review-likelihood') || !formHtml.includes('review-child-role')
          || !formHtml.includes('review-policy') || !formHtml.includes('review-situation')
          || !formHtml.includes('review-feedback') || !formHtml.includes('data-review-evidence')) {
        throw new Error('the review form must offer the verdict and every structured correction');
      }
      if (!formHtml.includes('1 event(s) in history')) {
        throw new Error('the existing review and its history count must render');
      }
      document.getElementById('review-assessment').value = 'a1';
      document.getElementById('review-verdict').value = 'correct_alert_needs_improvement';
      document.getElementById('review-category').value = 'bullying';
      document.getElementById('review-severity').value = 'moderate';
      document.getElementById('review-feedback').value = 'right call, wrong severity';
      await submitIncidentReview();
      for (let flush = 0; flush < 20; flush++) await Promise.resolve();
      if (!reviewPosted || reviewPosted.assessment_id !== 'a1'
          || reviewPosted.verdict !== 'correct_alert_needs_improvement'
          || reviewPosted.corrections.severity !== 'moderate'
          || reviewPosted.corrections.category !== 'bullying'
          || reviewPosted.feedback_text !== 'right call, wrong severity') {
        throw new Error('submitting must post the assessment, verdict, corrections and feedback');
      }
      if (!elements.get('review-status').textContent.includes('awaiting_approval')) {
        throw new Error('the synchronous candidate outcome must render in the review status');
      }
      await loadReviewHistory('inc-1', 'a1');
      if (!elements.get('review-history').innerHTML.includes('prior feedback')) {
        throw new Error('the review history must render the preserved prior feedback');
      }
      // Stale-response guard: a superseded regression-candidate response
      // (filter change, pagination, decision or auto-refresh) is discarded
      // instead of rendering over the newer one.
      let releaseStale;
      const staleGate = new Promise(resolve => {releaseStale = resolve;});
      let candidateCalls = 0;
      globalThis.fetch = async url => {
        if (!String(url).includes('regression-candidates')) {
          return {ok: true, json: async () => ({})};
        }
        candidateCalls += 1;
        if (candidateCalls === 1) {
          await staleGate;
          return {ok: true, json: async () => ({summary: {awaiting_approval: 1, approved: 0, conflicts: 0, in_gold: 0, rejected_or_unavailable: 0}, gold_source: {available: true, sha256: 'x', path: 'p'}, decisions_enabled: true, items: [{evaluation_id: 'stale-cand', guard_type: 'security', status: 'awaiting_approval', reviewed_at: '2026-12-14T10:00:00Z', human_ground_truth: {decision: true}}], next_cursor: null})};
        }
        return {ok: true, json: async () => ({summary: {awaiting_approval: 2, approved: 0, conflicts: 0, in_gold: 0, rejected_or_unavailable: 0}, gold_source: {available: true, sha256: 'x', path: 'p'}, decisions_enabled: true, items: [{evaluation_id: 'fresh-cand', guard_type: 'security', status: 'awaiting_approval', reviewed_at: '2026-12-14T11:00:00Z', human_ground_truth: {decision: false}}], next_cursor: null})};
      };
      const staleCandidates = loadRegressionCandidates();
      await Promise.resolve();
      await loadRegressionCandidates();
      releaseStale();
      await staleCandidates;
      const candidateHtml = elements.get('candidate-list').innerHTML;
      if (candidateHtml.includes('stale-cand')) {
        throw new Error('a superseded regression-candidate response must be discarded');
      }
      if (!candidateHtml.includes('fresh-cand')) {
        throw new Error('the newest regression-candidate response must win');
      }
      if (!elements.get('candidate-summary').innerHTML.includes('>2<')) {
        throw new Error('the newest regression-candidate summary counts must win');
      }
      // Review loop: "Review next sample" opens the oldest pending sample;
      // after a submitted label the page returns to the review entry point
      // (button clickable again) while the revealed panel stays open, the
      // estimates refresh for the selected estimation period, and the
      // in-panel confirmation lands in the post-reveal status node.
      // Emulate the real DOM: rewriting the review panel's innerHTML
      // replaces its #review-label-status node, so a reference captured
      // before the re-render is detached (the auto-created element stubs
      // otherwise live forever in the elements map).
      const reviewContainer = document.getElementById('quality-review-detail-body');
      let reviewHtml = reviewContainer.innerHTML || '';
      Object.defineProperty(reviewContainer, 'innerHTML', {
        get() {return reviewHtml;},
        set(value) {reviewHtml = value; elements.delete('review-label-status');}
      });
      let reviewScrolled = false;
      const reviewButton = document.getElementById('review-next');
      reviewButton.scrollIntoView = () => {reviewScrolled = true;};
      document.getElementById('quality-period-select').value = 'all';
      const reviewFetches = [];
      globalThis.fetch = async url => {
        const target = String(url);
        if (target.includes('quality-estimates')) {
          reviewFetches.push(target);
          return {ok: true, json: async () => ({guards: []})};
        }
        if (target.includes('regression-candidates')) {
          return {ok: true, json: async () => ({summary: {}, items: [], next_cursor: null, gold_source: {available: false}, decisions_enabled: true})};
        }
        if (target.includes('review-samples?')) {
          return {ok: true, json: async () => ({items: [{sample_id: 's-1', status: 'selected'}], next_cursor: null, stats: {}})};
        }
        if (target.includes('/label')) {
          return {ok: true, json: async () => ({sample_id: 's-1', status: 'reviewed', guard_type: 'security', human_label: 'true', analyzer_decision: 'true', judge_decision: 'true', agreement_stratum: 'true/true', inclusion_probability: 1, sampling_policy_version: 'stratified-v1', analyzer_model: 'm', judge_model: 'j', analyzer_reason: 'reason', label_history: [], serialized_input: '{"messages":[]}', evaluation_id: 'e-1', candidate: {status: 'awaiting_approval'}})};
        }
        if (target.includes('/review-samples/')) {
          return {ok: true, json: async () => ({sample_id: 's-1', status: 'selected', guard_type: 'security', evaluation_created_at: '2026-12-12T10:00:00Z', serialized_input: '{"messages":[{"id":"m1","sender":"other","text":"hi"}]}'})};
        }
        throw new Error('unexpected fetch ' + target);
      };
      await reviewNextSample();
      if (elements.get('quality-review-detail').hidden) {
        throw new Error('reviewing the next sample must open the detail panel');
      }
      if (!reviewContainer.innerHTML.includes('data-review-label')) {
        throw new Error('the pending sample must render the blind label buttons');
      }
      listeners.click({target: {closest: selector => selector === '[data-review-label]' ? {dataset: {reviewSampleId: 's-1', reviewLabel: 'true'}} : null}});
      for (let flush = 0; flush < 20; flush++) await Promise.resolve();
      if (!reviewFetches.length || !reviewFetches[reviewFetches.length - 1].includes('period=all')) {
        throw new Error('a submitted label must immediately refresh the estimates for the selected estimation period');
      }
      if (elements.get('review-next-meta').textContent !== 'Label saved.') {
        throw new Error('after labeling the page must confirm at the review entry point');
      }
      if (!reviewScrolled) {
        throw new Error('after labeling the page must return to the review entry point so the next sample is one click away');
      }
      if (elements.get('quality-review-detail').hidden) {
        throw new Error('the revealed panel must stay open below for inspection and corrections');
      }
      if (!reviewContainer.innerHTML.includes('Representative review · labeled')) {
        throw new Error('the reveal must render the decisions and explanations');
      }
      if (!document.getElementById('review-label-status').textContent.includes('Label saved')) {
        throw new Error('the label confirmation must render in the revealed panel (the reveal replaces the status node)');
      }
    })().catch(error => {console.error(error); process.exitCode = 1});
    """

    result = subprocess.run(
        [node, "-"],
        check=False,
        input=harness + executable_script + render,
        text=True,
        capture_output=True,
    )
    assert result.returncode == 0, result.stderr


def test_guard_overview_cognitive_discovery_renders_taxonomy_visualizations() -> None:
    """Cognitive-mode discovery: colored policy outcomes (requires review
    exactly once, technical failures separate), a severity × likelihood
    heatmap, compact taxonomy bar charts, preserved Newsletter reporting —
    and the legacy analyzer–judge sections hidden while cognitive is
    active (they return for legacy/universal modes)."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is unavailable")
    script = GUARD_OVERVIEW_PAGE.split("<script>", 1)[1].split("</script>", 1)[0]
    result = subprocess.run(
        [node, "--check", "-"],
        check=False,
        input=script,
        text=True,
        capture_output=True,
    )
    assert result.returncode == 0, result.stderr
    startup = (
        "bindAgreementFilters(()=>{const stats=++statsSeq;loadJudgeAgreement();"
        "loadQualityEstimates(stats)});\n"
        "$('judge-period').onchange=()=>{$('incident-browser').hidden=true;"
        "$('technical-failure-browser').hidden=true;$('incident-detail').hidden=true;"
        "loadAll()};\n"
        "$('quality-guard-select').onchange=()=>{$('quality-version-select').value='';const stats=++statsSeq;loadQualityEstimates(stats)};\n"
        "$('quality-version-select').onchange=()=>{const stats=++statsSeq;loadQualityEstimates(stats)};\n"
        "$('quality-period-select').onchange=()=>{const stats=++statsSeq;"
        "renderPeriodBadges();loadQualityEstimates(stats)};\n"
        "$('candidate-guard-filter').onchange=()=>loadRegressionCandidates();\n"
        "$('candidate-source-filter').onchange=()=>loadRegressionCandidates();\n"
        "$('candidate-status-filter').onchange=()=>loadRegressionCandidates();\n"
        "$('candidate-population-filter').onchange=()=>loadRegressionCandidates();\n"
        "loadAll();\n"
        "setInterval(()=>{if(!state.paused)loadAll()},60000);"
    )
    executable_script = script.replace(startup, "")
    assert executable_script != script
    harness = """
    const elements = new Map();
    globalThis.document = {
      getElementById(id) {
        if (!elements.has(id)) elements.set(id, {
          value: '',
          options: [],
          attrs: {},
          hidden: false,
          setAttribute(name, value) {this.attrs[name] = value;},
          focus() {},
          scrollIntoView() {},
          closest() {return null;},
          querySelector() {return null;},
        });
        return elements.get(id);
      },
      addEventListener() {},
      querySelector() {return null;},
    };
    globalThis.setInterval = () => 0;
    globalThis.setTimeout = () => 0;
    globalThis.clearTimeout = () => 0;
    """
    render = """
    state.opsSnapshot = {sections: {ai_costs: {available: true, cognitive_breakdown: {
      batches: {batches: 42, failed_batches: 2, requires_review_batches: 4},
      outcomes: [
        {status: 'ready', policy_decision: 'alert', count: 12},
        {status: 'ready', policy_decision: 'no_alert', count: 24},
        {status: 'requires_review', policy_decision: 'review', count: 4},
        {status: 'unresolved', policy_decision: 'unresolved', count: 2},
      ],
    }}}};
    renderOverviewDiscovery({analysis_mode: 'cognitive', sections: {
      cognitive: {
        available: true,
        summary: {
          batches: {total: 42, successful: 40, technical_failures: 2, requires_review: 4},
          failures: {unresolved: 2, pending_retry: 1, terminal: 1},
          situations: {total: 0, with_harms: 0, without_harms: 0, unknown: 0},
          harms: {total: 0, complete: 0, incomplete: 0, missing_severity: 0, missing_likelihood: 0},
        },
        label_sets: {
          severity: ['none', 'low', 'moderate', 'high', 'uncertain'],
          likelihood: ['unlikely', 'possible', 'likely', 'evident', 'uncertain'],
          event_role: ['target', 'participant', 'witness'],
          conversation_role: ['recipient', 'group_member'],
          reality: ['occurred', 'planned'],
          communication_mode: ['literal', 'joking'],
        },
        severity_counts: [{severity: 'high', count: 8}, {severity: 'low', count: 14}],
        likelihood_counts: [{likelihood: 'evident', count: 3}, {likelihood: 'unlikely', count: 37}],
        event_role_counts: [{label: 'target', count: 18}, {label: 'participant', count: 12}],
        conversation_role_counts: [{label: 'recipient', count: 19}, {label: 'group_member', count: 21}],
        reality_counts: [{label: 'occurred', count: 26}, {label: 'planned', count: 6}],
        communication_mode_counts: [{label: 'literal', count: 32}, {label: 'joking', count: 7}],
        harm_pairs: [{severity: 'high', likelihood: 'evident', count: 3},
                     {severity: 'low', likelihood: 'unlikely', count: 14}],
        notes: '',
      },
      categories: {
        available: true,
        rows: [{key: 'screen_time', label: 'Screen time & digital habits',
                cells: {newsletter: {supported: true, category: 'screen_time', count: 3}}}],
        totals: {newsletter: 3},
      },
    }});
    const discovery = elements.get('category-table').innerHTML;
    // Explanations stay available, but do not consume the default layout.
    if (!discovery.includes('<details class="metric-note" data-note-key="harm-taxonomy"><summary>About the harm taxonomy</summary>') ||
        !discovery.includes("The active analyzer's actual category breakdown") ||
        !discovery.includes('<details class="metric-note" data-note-key="policy-outcomes">') ||
        !discovery.includes('<details class="metric-note" data-note-key="harm-charts">')) {
      throw new Error('taxonomy explanations must be collapsed by default');
    }
    openMetricNotes.add('harm-taxonomy');
    if (metricNoteOpen('harm-taxonomy') !== ' open' || metricNoteOpen('policy-outcomes') !== '') {
      throw new Error('expanded notes must keep independent refresh state');
    }
    openMetricNotes.delete('harm-taxonomy');
    // Policy outcomes: colored chips, requires review exactly once,
    // technical failures separate.
    if (discovery.split('Requires review · semantic uncertainty').length !== 2 ||
        discovery.includes('Requires review (policy)') || discovery.includes('(policy)')) {
      throw new Error('requires review must render exactly once');
    }
    if (!discovery.includes('oc-alert') || !discovery.includes('oc-noalert') ||
        !discovery.includes('oc-review') || !discovery.includes('oc-tech')) {
      throw new Error('policy outcomes must render with distinct colors');
    }
    if (!discovery.includes('<b>12</b>') || !discovery.includes('<b>24</b>') ||
        !discovery.includes('<b>4</b>')) {
      throw new Error('policy outcome counts did not render');
    }
    // Attempt-level failure counts stay in the Operations Center: the
    // unresolved attempt outcome (count 2) must NOT render as a chip
    // here, and the footnote must not carry a failed-attempts number.
    if (discovery.includes('<b>2</b>') || discovery.includes('Unresolved (technical)') ||
        discovery.includes('failed attempts:')) {
      throw new Error('attempt-level technical-failure metrics must stay in the Operations Center');
    }
    // Severity × likelihood heatmap with intensity-scaled cells.
    if (!discovery.includes('class="heat"') ||
        !discovery.includes('class="hcell"') || !discovery.includes('rgba(42,120,208,') ||
        !discovery.includes('Severity × likelihood')) {
      throw new Error('severity × likelihood must render as a heatmap');
    }
    const heatmap = discovery.slice(discovery.indexOf('class="heat"'));
    if (heatmap.indexOf('<b>3</b>') < 0 || heatmap.indexOf('<b>14</b>') < 0) {
      throw new Error('heatmap cells must carry the correlated pair counts');
    }
    // Compact taxonomy bar charts for every axis.
    for (const axis of ['Harm severity', 'Harm likelihood', 'Identity — event role',
                        'Identity — conversation role', 'Reality', 'Communication mode']) {
      if (!discovery.includes(axis)) throw new Error('compact chart missing: ' + axis);
    }
    if (!discovery.includes('class="drow"') || !discovery.includes('class="db"')) {
      throw new Error('taxonomy distributions must render as compact bar charts');
    }
    // Newsletter reporting preserved, in a collapsible.
    if (!discovery.includes('Newsletter incidents (preserved reporting)') ||
        !discovery.includes('data-alert-type="newsletter"')) {
      throw new Error('newsletter incident reporting must be preserved');
    }
    // Newsletter V2 is a separate population: post states are retained,
    // while window events belong to the selected reporting period.
    renderNewsletterSummary({available: true, post_states: [
      {post_state: 'fully_assessed', count: 19},
      {post_state: 'partially_assessed', count: 3},
      {post_state: 'awaiting_evidence', count: 2},
      {post_state: 'semantically_unresolved', count: 1},
      {post_state: 'terminally_unavailable', count: 4}
    ], window_stats: [
      {status: 'committed', count: 8, positive_windows: 2},
      {status: 'deferred', count: 5, positive_windows: 3}
    ], semantic_outcomes: [
      {decision: 'alert', severity: 'high', evidence_status: 'sufficient', count: 7},
      {decision: 'no_alert', severity: 'none', evidence_status: 'unavailable', count: 11},
      {decision: 'unresolved', severity: null, evidence_status: null, count: 2}
    ], semantic_harms: [{label: 'violence', count: 7}]}, true);
    const newsletter = elements.get('category-table').innerHTML.slice(discovery.length);
    for (const fragment of ['Newsletter Analysis Summary', 'all retained posts',
      '<b>29</b><span>Total tracked posts', '<b>19</b><span>Fully assessed',
      '<b>3</b><span>Partially assessed', '<b>2</b><span>Awaiting evidence',
      '<b>1</b><span>Semantically unresolved', '<b>4</b><span>Terminally unavailable',
      '<b>8</b><span>Committed windows', '<b>2</b><span>Positive windows',
      'Newsletter semantic analysis', '<b>7</b><span>Parent should know',
      '<b>11</b><span>Parent need not know',
      '<b>2</b><span>Unresolved', 'Harm categories', 'violence', 'Post severity',
      'high', 'Evidence status', 'sufficient', 'unavailable', 'unknown',
      '<details class="metric-note" data-note-key="newsletter-summary">']) {
      if (!newsletter.includes(fragment)) throw new Error('newsletter summary missing: ' + fragment);
    }
    renderNewsletterSummary({available: true, post_states: [], window_stats: []}, true);
    if (!elements.get('category-table').innerHTML.endsWith('Newsletter semantic analysis is currently unavailable.</p>')) {
      throw new Error('missing semantic data must not render zero metrics');
    }
    renderNewsletterSummary({available: true, post_states: [], window_stats: []}, false);
    if (!elements.get('category-table').innerHTML.endsWith('Newsletter V2 summary is currently unavailable.</p>')) {
      throw new Error('stale newsletter snapshot must not render zero metrics');
    }
    // The legacy analyzer–judge sections are replaced by the
    // situation-level Cognitive Judge matrix in cognitive mode and
    // restored for legacy modes (historical data preserved): the
    // section itself stays visible — it hosts the cognitive matrix.
    if (elements.get('uncertainty').hidden !== false ||
        elements.get('judge-binary-toolbar').hidden !== true ||
        elements.get('judge-agreement').hidden !== true ||
        elements.get('cognitive-judge-agreement').hidden !== false ||
        elements.get('quality').hidden !== false) {
      throw new Error('cognitive mode must swap the legacy judge surface for the cognitive matrix');
    }
    renderOverviewDiscovery({analysis_mode: 'legacy', sections: {categories: {available: false}}});
    if (elements.get('uncertainty').hidden !== false ||
        elements.get('judge-binary-toolbar').hidden !== false ||
        elements.get('judge-agreement').hidden !== false ||
        elements.get('cognitive-judge-agreement').hidden !== true ||
        elements.get('quality').hidden !== false) {
      throw new Error('legacy mode must restore the legacy sections');
    }
    """
    result = subprocess.run(
        [node, "-"],
        check=False,
        input=harness + executable_script + render,
        text=True,
        capture_output=True,
    )
    assert result.returncode == 0, result.stderr


def test_guard_overview_cognitive_summary_renders_reconciled_levels() -> None:
    """The Cognitive Analysis Summary renders the three counting levels
    (batches / situations / harms) with their units, the harm
    distributions carry their totals plus the unknown (missing) bucket,
    and the unknown row stays visually distinct from contract labels
    like the analyzer's explicit 'uncertain' severity."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is unavailable")
    script = GUARD_OVERVIEW_PAGE.split("<script>", 1)[1].split("</script>", 1)[0]
    result = subprocess.run(
        [node, "--check", "-"],
        check=False,
        input=script,
        text=True,
        capture_output=True,
    )
    assert result.returncode == 0, result.stderr
    startup = (
        "bindAgreementFilters(()=>{const stats=++statsSeq;loadJudgeAgreement();"
        "loadQualityEstimates(stats)});\n"
        "$('judge-period').onchange=()=>{$('incident-browser').hidden=true;"
        "$('technical-failure-browser').hidden=true;$('incident-detail').hidden=true;"
        "loadAll()};\n"
        "$('quality-guard-select').onchange=()=>{$('quality-version-select').value='';const stats=++statsSeq;loadQualityEstimates(stats)};\n"
        "$('quality-version-select').onchange=()=>{const stats=++statsSeq;loadQualityEstimates(stats)};\n"
        "$('quality-period-select').onchange=()=>{const stats=++statsSeq;"
        "renderPeriodBadges();loadQualityEstimates(stats)};\n"
        "$('candidate-guard-filter').onchange=()=>loadRegressionCandidates();\n"
        "$('candidate-source-filter').onchange=()=>loadRegressionCandidates();\n"
        "$('candidate-status-filter').onchange=()=>loadRegressionCandidates();\n"
        "$('candidate-population-filter').onchange=()=>loadRegressionCandidates();\n"
        "loadAll();\n"
        "setInterval(()=>{if(!state.paused)loadAll()},60000);"
    )
    executable_script = script.replace(startup, "")
    assert executable_script != script
    harness = """
    const elements = new Map();
    globalThis.document = {
      getElementById(id) {
        if (!elements.has(id)) elements.set(id, {
          value: '',
          options: [],
          attrs: {},
          hidden: false,
          setAttribute(name, value) {this.attrs[name] = value;},
          focus() {},
          scrollIntoView() {},
          closest() {return null;},
          querySelector() {return null;},
        });
        return elements.get(id);
      },
      addEventListener() {},
      querySelector() {return null;},
    };
    globalThis.setInterval = () => 0;
    globalThis.setTimeout = () => 0;
    globalThis.clearTimeout = () => 0;
    """
    render = """
    state.opsSnapshot = {sections: {ai_costs: {available: true, cognitive_breakdown: {
      batches: {batches: 5, failed_batches: 1, requires_review_batches: 0},
      outcomes: [
        {status: 'ready', policy_decision: 'no_alert', count: 4},
        {status: 'unresolved', policy_decision: 'unresolved', count: 1},
      ],
    }}}};
    renderOverviewDiscovery({analysis_mode: 'cognitive', sections: {
      cognitive: {
        available: true,
        summary: {
          batches: {total: 5, successful: 4, technical_failures: 1, requires_review: 0},
          failures: {unresolved: 1, pending_retry: 0, terminal: 1},
          situations: {total: 7, with_harms: 3, without_harms: 3, unknown: 1},
          harms: {total: 4, complete: 2, incomplete: 2, missing_severity: 1, missing_likelihood: 1},
        },
        label_sets: {
          severity: ['none', 'low', 'moderate', 'high', 'uncertain'],
          likelihood: ['unlikely', 'possible', 'likely', 'evident', 'uncertain'],
          event_role: ['target', 'participant'],
          conversation_role: ['recipient'],
          reality: ['occurred'],
          communication_mode: ['literal'],
        },
        severity_counts: [{severity: 'low', count: 1}, {severity: 'moderate', count: 1}, {severity: null, count: 1}, {severity: 'high', count: 1}],
        likelihood_counts: [{likelihood: 'possible', count: 1}, {likelihood: 'evident', count: 2}, {likelihood: null, count: 1}],
        event_role_counts: [{label: 'target', count: 3}],
        conversation_role_counts: [{label: 'recipient', count: 3}],
        reality_counts: [{label: 'occurred', count: 2}],
        communication_mode_counts: [{label: 'literal', count: 2}],
        harm_pairs: [{severity: 'high', likelihood: 'evident', count: 1},
                     {severity: 'low', likelihood: 'possible', count: 1},
                     {severity: 'moderate', likelihood: null, count: 1},
                     {severity: null, likelihood: 'evident', count: 1}],
        notes: '',
      },
      categories: {available: true, rows: [], totals: {}},
    }});
    const discovery = elements.get('category-table').innerHTML;
    // The three summary levels with their counting units.
    for (const level of ['Analysis level', 'Situation level', 'Harm level']) {
      if (!discovery.includes(level)) throw new Error('summary level missing: ' + level);
    }
    for (const chip of ['Total analysis batches', 'Successful analyses', 'Technical failures · unresolved terminal',
                        'Pending retries · retry scheduled',
                        'Total extracted situations', 'Situations with harms', 'Situations without harms',
                        'Harm status unknown', 'Total detected harms', 'Complete severity + likelihood',
                        'Incomplete assessments']) {
      if (!discovery.includes(chip)) throw new Error('summary chip missing: ' + chip);
    }
    for (const metric of ['batches_total', 'batches_successful', 'situations_total',
                          'situations_with_harms', 'situations_without_harms', 'situations_unknown',
                          'harms_total', 'harms_complete', 'harms_incomplete',
                          'policy_alert', 'policy_no_alert', 'policy_review']) {
      if (!discovery.includes('data-cognitive-metric="' + metric + '"')) {
        throw new Error('missing cognitive drill-down: ' + metric);
      }
    }
    if (!discovery.includes('Cognitive Analysis Summary')) {
      throw new Error('summary heading missing');
    }
    // Technical failures and pending retries are separate populations,
    // each drilling into its own unresolved-operation browser, and the
    // counting unit (operations, never attempts) is disclosed.
    if (!discovery.includes('data-failure-drill') || !discovery.includes('data-status="terminal"')
        || !discovery.includes('data-status="pending"')) {
      throw new Error('technical failures and pending retries must drill down separately');
    }
    if (!discovery.includes('never attempts')) {
      throw new Error('the failure counting-unit note is missing');
    }
    // Failed-analysis situations are unknown, never counted as without
    // harms, and the correlation gate is disclosed.
    if (!discovery.includes('their harm status is unknown, never "no harms"')) {
      throw new Error('unknown-situation note missing');
    }
    if (!discovery.includes('correlated into one harm only when its batch analyzed a single situation')) {
      throw new Error('correlation-gate note missing');
    }
    // Missing-side breakdown note distinguishing unknown from 'uncertain'.
    if (!discovery.includes('missing severity') || !discovery.includes('missing data (unknown), distinct from the analyzer') || !discovery.includes('&#39;uncertain&#39; label')) {
      throw new Error('missing-side note must distinguish unknown from uncertain');
    }
    // Harm distributions carry totals and the unknown bucket as a row
    // distinct from contract labels.
    if (!discovery.includes('4 harms')) throw new Error('harm distribution totals missing');
    const sevChart = discovery.slice(discovery.indexOf('Harm severity'));
    if (!sevChart.includes('drow unknown') || !sevChart.includes('>unknown<')) {
      throw new Error('severity chart must render the unknown bucket');
    }
    const likChart = discovery.slice(discovery.indexOf('Harm likelihood'));
    if (!likChart.includes('drow unknown')) {
      throw new Error('likelihood chart must render the unknown bucket');
    }
    // The 'uncertain' contract label renders as its own row in the same
    // chart — never merged with unknown.
    if (!discovery.includes('>uncertain<')) {
      throw new Error("'uncertain' label row missing");
    }
    // Situation-level axes label their counting unit (occurrences).
    if (!discovery.includes('occurrences')) throw new Error('occurrence unit label missing');
    """
    result = subprocess.run(
        [node, "-"],
        check=False,
        input=harness + executable_script + render,
        text=True,
        capture_output=True,
    )
    assert result.returncode == 0, result.stderr


async def test_guard_overview_feedback_drilldown_service_errors_map_to_422() -> None:
    """Service-level validation errors (defense in depth under the route
    validation) surface as 422, never a 500."""
    sessions = InMemoryWaitingListSessionRepository()
    tokens = WaitingListTokenService(sessions)
    admin_session = await _admin_session(tokens)
    service = FakeOperationsService()
    overview = FakeGuardOverviewService()

    async def reject_human(**kwargs):
        raise ValueError("invalid classification: confirmed_great")

    async def reject_parent(**kwargs):
        raise ValueError("invalid parent-feedback rating")

    overview.list_human_feedback = reject_human  # type: ignore[method-assign]
    overview.list_parent_feedback = reject_parent  # type: ignore[method-assign]
    async with _client(
        service, tokens, {"admin"}, FakeOpsSnapshot(), overview=overview
    ) as client:
        human = await client.get(
            "/api/debug/guard/admin/overview/human-feedback",
            cookies={"wls": admin_session},
        )
        parent = await client.get(
            "/api/debug/guard/admin/overview/parent-feedback",
            cookies={"wls": admin_session},
        )

    assert human.status_code == 422
    assert human.json()["detail"] == "invalid classification: confirmed_great"
    assert parent.status_code == 422
    assert parent.json()["detail"] == "invalid parent-feedback rating"


async def test_guard_overview_incident_route_guards() -> None:
    """The remaining incident drill-down route guards: service-level
    validation errors map to 422, unwired services to 503, and the
    review-history route validates its required parameter."""
    sessions = InMemoryWaitingListSessionRepository()
    tokens = WaitingListTokenService(sessions)
    admin_session = await _admin_session(tokens)
    service = FakeOperationsService()
    overview = FakeGuardOverviewService()
    reviews = FakeIncidentReviewService()
    async with _client(
        service,
        tokens,
        {"admin"},
        FakeOpsSnapshot(),
        overview=overview,
        incident_reviews=reviews,
    ) as client:
        ok = await client.get(
            "/api/debug/guard/admin/overview/incidents",
            cookies={"wls": admin_session},
        )
        bad_alert_type = await client.get(
            "/api/debug/guard/admin/overview/incidents",
            params={"alert_type": "cognitive"},
            cookies={"wls": admin_session},
        )
        bad_cursor = await client.get(
            "/api/debug/guard/admin/overview/incidents",
            params={"before_created_at": "2026-12-14T00:00:00+00:00"},
            cookies={"wls": admin_session},
        )
        review_history = await client.get(
            "/api/debug/guard/admin/overview/incidents/inc-1/review",
            params={"assessment_id": "a1"},
            cookies={"wls": admin_session},
        )
        review_history_missing_param = await client.get(
            "/api/debug/guard/admin/overview/incidents/inc-1/review",
            cookies={"wls": admin_session},
        )
        unauthorized = await client.get(
            "/api/debug/guard/admin/overview/incidents/inc-1/review",
            params={"assessment_id": "a1"},
        )
    async with _client(service, tokens, {"admin"}, FakeOpsSnapshot()) as client:
        unwired_list = await client.get(
            "/api/debug/guard/admin/overview/incidents",
            cookies={"wls": admin_session},
        )
        unwired_history = await client.get(
            "/api/debug/guard/admin/overview/incidents/inc-1/review",
            params={"assessment_id": "a1"},
            cookies={"wls": admin_session},
        )

    assert ok.status_code == 200
    assert bad_alert_type.status_code == 422
    assert bad_cursor.status_code == 422
    assert review_history.status_code == 200
    assert review_history_missing_param.status_code == 422
    assert unauthorized.status_code == 401
    assert unwired_list.status_code == 503
    assert unwired_history.status_code == 503


async def test_regression_candidates_population_scoping() -> None:
    """The population filter scopes the candidate listing to the current
    analyzer population (Cognitive + Newsletter) or the legacy binary
    populations; it is mutually exclusive with guard_type, and the
    response echoes the scope with the filtered total."""
    sessions = InMemoryWaitingListSessionRepository()
    tokens = WaitingListTokenService(sessions)
    admin_session = await _admin_session(tokens)
    service = FakeOperationsService()
    candidates = FakeRegressionCandidatesService()
    async with _client(
        service,
        tokens,
        {"admin"},
        FakeOpsSnapshot(),
        candidates=candidates,
    ) as client:
        current = await client.get(
            "/api/debug/guard/admin/regression-candidates",
            params={"population": "current", "status": "awaiting_approval"},
            cookies={"wls": admin_session},
        )
        legacy = await client.get(
            "/api/debug/guard/admin/regression-candidates",
            params={"population": "legacy"},
            cookies={"wls": admin_session},
        )
        invalid = await client.get(
            "/api/debug/guard/admin/regression-candidates",
            params={"population": "future"},
            cookies={"wls": admin_session},
        )
        conflicting = await client.get(
            "/api/debug/guard/admin/regression-candidates",
            params={"population": "current", "guard_type": "security"},
            cookies={"wls": admin_session},
        )
        unauthorized = await client.get(
            "/api/debug/guard/admin/regression-candidates",
            params={"population": "current"},
        )

    assert current.status_code == 200
    assert current.json()["population"] == "current"
    assert candidates.calls[-2] == {
        "method": "list_candidates",
        "guard_type": None,
        "status": "awaiting_approval",
        "source": None,
        "population": "current",
        "limit": 50,
        "before_reviewed_at": None,
        "before_evaluation_id": None,
    }
    assert legacy.status_code == 200
    assert legacy.json()["population"] == "legacy"
    assert invalid.status_code == 422
    assert conflicting.status_code == 422
    assert unauthorized.status_code == 401
