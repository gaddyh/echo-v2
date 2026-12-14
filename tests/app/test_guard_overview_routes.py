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
    _client,
)


class FakeGuardOverviewService:
    """Static guard-overview service for route-level tests."""

    def __init__(self) -> None:
        self.overview_calls: list[dict[str, object]] = []
        self.incident_calls: list[dict[str, object]] = []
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
                "feedback": {
                    "available": True,
                    "ratings": {"helpful": 1},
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
            },
        }

    async def overview(self, **kwargs):
        self.overview_calls.append(kwargs)
        return {**self.payload, "period": kwargs.get("period", "24h")}

    async def list_incidents(self, **kwargs):
        self.incident_calls.append(kwargs)
        return {
            "generated_at": "2026-12-14T12:00:00+00:00",
            "alert_type": kwargs.get("alert_type"),
            "status": kwargs.get("status"),
            "window": kwargs.get("window", "all"),
            "since": None,
            "total_matching": 1,
            "next_cursor": None,
            "items": [
                {
                    "id": "inc-1",
                    "alert_type": "security",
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
    assert overview.overview_calls == [{"period": "today"}]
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
            params={"alert_type": "newsletter", "window": "7d", "status": "open"},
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

    assert ok.status_code == 200
    assert ok.json()["total_matching"] == 1
    assert ok.json()["items"][0]["assessment_count"] == 2
    assert overview.incident_calls == [
        {
            "alert_type": "newsletter",
            "status": "open",
            "window": "7d",
            "limit": 50,
            "before_created_at": None,
            "before_id": None,
        }
    ]
    assert unauthorized.status_code == 401
    assert bad_type.status_code == 422
    assert bad_status.status_code == 422
    assert bad_window.status_code == 422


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
        "loadReviewStats(stats)});\n"
        "$('judge-period').onchange=loadAll;\n"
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
    };
    globalThis.setInterval = () => 0;
    globalThis.setTimeout = () => 0;
    globalThis.clearTimeout = () => 0;
    """
    render = """
    renderIncidents({available: true, totals: {
      cumulative_retained: 3, period: 1, today: 1, last_7d: 2, last_30d: 3,
      open: 2, recurrences: 1, re_notified: 1,
    }, by_type: {
      security: {cumulative_retained: 2, period: 1, today: 1, last_7d: 1, last_30d: 2, open: 1, recurrences: 0, re_notified: 1},
      exposure: {cumulative_retained: 1, period: 0, today: 0, last_7d: 1, last_30d: 1, open: 0, recurrences: 1, re_notified: 0},
      newsletter: {cumulative_retained: 0, period: 0, today: 0, last_7d: 0, last_30d: 0, open: 0, recurrences: 0, re_notified: 0},
    }});
    const kpis = elements.get('discovery-kpis').innerHTML;
    const incidentTable = elements.get('incidents-by-analyzer').innerHTML;
    if (!incidentTable.includes('data-incident-drill data-alert-type="security" data-window="7d"') ||
        !incidentTable.includes('data-incident-drill data-window="all"')) {
      throw new Error('incident counts are not clickable drill-downs per window');
    }
    if (!incidentTable.includes('class="count-link zero"')) {
      throw new Error('a legitimate zero must render as a zero, not N/A');
    }
    if (!kpis.includes('Cumulative (retained)')) {
      throw new Error('cumulative must be labeled as retained rows');
    }
    if (!kpis.includes('data-status="open"') || !incidentTable.includes('data-status="open"')) {
      throw new Error('open counts must drill into open incidents only (status=open)');
    }
    renderAssessments({available: true, security: {period: 1, today: 1, last_7d: 1, last_30d: 2, cumulative_retained: 4}, exposure: {period: 0, today: 0, last_7d: 1, last_30d: 1, cumulative_retained: 2}, newsletter: {period: 0, today: 0, last_7d: 0, last_30d: 0, cumulative_retained: 1}, exposure_categories: {bullying: {today: 1, last_7d: 1, last_30d: 1, cumulative_retained: 2}}}, {available: true, totals: {recurrences: 1, re_notified: 1}});
    const context = elements.get('discovery-context').innerHTML;
    const categories = elements.get('exposure-categories').innerHTML;
    if (!context.includes('not incident counts') || !context.includes('Recurrences (linked, retained)')) {
      throw new Error('assessment positives must stay visually separate from incidents');
    }
    if (!context.includes('>4</td>') || !categories.includes('>2</td>')) {
      throw new Error('nonzero cumulative assessment and category counts must render their values');
    }
    if (context.includes('N/A') && context.includes('positive assessments</td><td class="num"><span class="na">')) {
      throw new Error('cumulative assessment column must not render N/A');
    }
    renderQuality({selected_total: 3, reviewed: 1, selected_pending: 2, expired: 0});
    const quality = elements.get('quality-body').innerHTML;
    if (!quality.includes('not yet available') ||
        !quality.includes('not ground truth') ||
        !quality.includes('Human-labeled')) {
      throw new Error('quality section must show the unavailable state, not agreement as accuracy');
    }
    renderValue(
      {sections: {incidents: {available: true, totals: {period: 2}}, feedback: {available: true, ratings: {helpful: 1}, feedback_eligible_sent: 0, feedback_rated: 0, response_rate: null}, latency: {available: true, p50_s: null, p95_s: null, notified_incidents: 0}}},
      {sections: {notifications: {available: true, summary: {sent: 4, scheduled: 1, failed: 0, skipped: 0}}}}
    );
    const value = elements.get('value-body').innerHTML;
    if (!value.includes('Feedback: helpful') || !value.includes('N/A')) {
      throw new Error('feedback counts must render and missing response rate must be N/A');
    }
    renderValue(
      {sections: {incidents: {available: false}, feedback: {available: true, ratings: {}, feedback_eligible_sent: 2, feedback_rated: 1, response_rate: 0.5}, latency: {available: true, p50_s: 1800, p95_s: 2400, notified_incidents: 1}}},
      {sections: {}}
    );
    const value2 = elements.get('value-body').innerHTML;
    if (!value2.includes('50.0%') || !value2.includes('Incidents detected') || !value2.includes('N/A')) {
      throw new Error('unavailable incident count must render N/A, never a fabricated value');
    }
    renderEconomics({sections: {
      ai_costs: {available: true, monitored_users: 2, overview: {total_cost_usd: 1.5}, cost_per_monitored_user_usd: 0.75},
      overview: {available: true, notifications_failed_period: 0, messages_failed_exhausted: null, messages_pending_processing: 3, overdue_guard_chats: 0},
    }});
    const economics = elements.get('economics-body').innerHTML;
    if (!economics.includes('/debug/guard/admin')) {
      throw new Error('health and economics must link to the Operations Center');
    }
    if (economics.includes('NaN')) {
      throw new Error('currency rendering must never produce NaN');
    }
    if (!economics.includes('$1.50') || !economics.includes('$0.75')) {
      throw new Error('currency values must render as formatted USD');
    }
    if (!economics.includes('N/A') || economics.includes('exhausted)</span><strong>0</strong>')) {
      throw new Error('missing telemetry must stay N/A, never zero');
    }
    state.opsSnapshot = {sections: {notifications: {summary: {sent: 5}}}};
    (async () => {
      let requests = [];
      let page = 0;
      globalThis.fetch = async url => {
        requests.push(String(url));
        if (String(url).includes('/overview/incidents')) {
          page += 1;
          const items = page === 1 ? [
            {id: 'inc-1', alert_type: 'security', child_name: 'Shay', created_at: '2026-12-14T10:00:00Z',
             last_seen_at: '2026-12-14T10:00:00Z', closed_at: null, related_incident_id: null,
             notification_version: 1, assessment_count: 2, evidence_count: 3, summary: 's'},
            {id: 'inc-2', alert_type: 'security', child_name: 'Shay', created_at: '2026-12-14T09:00:00Z',
             last_seen_at: '2026-12-14T09:00:00Z', closed_at: null, related_incident_id: null,
             notification_version: 1, assessment_count: 1, evidence_count: 1, summary: 's'}
          ] : [
            {id: 'inc-3', alert_type: 'security', child_name: 'Shay', created_at: '2026-12-14T08:00:00Z',
             last_seen_at: '2026-12-14T08:00:00Z', closed_at: null, related_incident_id: null,
             notification_version: 1, assessment_count: 1, evidence_count: 1, summary: 's'}
          ];
          return {ok: true, json: async () => ({window: 'all', total_matching: 3, next_cursor: page === 1 ? {created_at: '2026-12-14T09:00:00Z', id: 'inc-2'} : null, items})};
        }
        if (String(url).includes('judge-agreement')) {
          return {ok: true, json: async () => ({period: '24h', matrices: {}})};
        }
        throw new Error('unexpected fetch ' + url);
      };
      // Drill-down with pagination: two pages, cursor params on the second.
      await loadIncidents({alert_type: 'security', window: 'all', status: 'open'});
      if (!requests[0].includes('status=open')) {
        throw new Error('open drill-down must pass status=open to the API');
      }
      if (elements.get('incident-more').hidden) {
        throw new Error('load-more must be visible when a next page exists');
      }
      if (!elements.get('incident-list').innerHTML.includes('inc-2') ||
          elements.get('incident-list').innerHTML.includes('inc-3')) {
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
      // Stale-response guard: an agreement response for a foreign period is
      // discarded instead of rendering over the current one.
      document.getElementById('judge-agreement');
      elements.get('judge-agreement').innerHTML = 'current-period-matrices';
      globalThis.fetch = async () => ({ok: true, json: async () => ({period: 'today', matrices: {}})});
      await loadJudgeAgreement();
      if (elements.get('judge-agreement').innerHTML !== 'current-period-matrices') {
        throw new Error('stale agreement response must be discarded');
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
