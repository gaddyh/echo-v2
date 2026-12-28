from __future__ import annotations

import shutil
import subprocess
from datetime import datetime, timezone

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from echo_v2.app.guard_admin_dashboard_page import ADMIN_DASHBOARD_PAGE
from echo_v2.app.guard_operations_routes import build_guard_operations_router
from echo_v2.evals.feedback_candidates import validate_explicit_ground_truth
from echo_v2.persistence.waiting_list_tokens import InMemoryWaitingListSessionRepository
from echo_v2.services.guard_simple_telemetry_service import GuardActivityResponse
from echo_v2.services.ops_health_rules import OpsHealthRules
from echo_v2.services.waiting_list_token_service import WaitingListTokenService


class FakeOperationsService:
    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []
        self.response = GuardActivityResponse(
            guardian_user_id="guardian",
            generated_at=datetime(2026, 10, 15, tzinfo=timezone.utc),
            summary={
                "analyzed": 1,
                "yes": 1,
                "no": 0,
                "unknown": 0,
                "notifications": 1,
            },
            children=({"id": "child", "name": "Shay"},),
            analyses=(
                {
                    "id": "assessment-1",
                    "decision": "yes",
                    "child_name": "Shay",
                    "chat_name": "Class group",
                    "created_at": datetime(2026, 10, 15, tzinfo=timezone.utc),
                    "message_count": 37,
                    "summary": "Repeated humiliation.",
                    "delivery": {"status": "sent", "label": "Sent"},
                },
            ),
            next_cursor=None,
        )

    async def list_activity(self, **kwargs):
        self.calls.append(kwargs)
        if kwargs["session_id"] == "expired":
            return None
        return self.response

    async def get_analysis(self, **kwargs):
        return {"id": kwargs["assessment_id"], "decision": "yes"}

    async def get_context(self, **kwargs):
        return {"trust": "exact message selection, verified content", "messages": []}


class FakeOpsSnapshot:
    """Static ops snapshot for route-level tests (service tested separately)."""

    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []
        self.payload = {
            "generated_at": "2026-11-27T12:00:00+00:00",
            "period": "24h",
            "period_seconds": 86400,
            "filters": {"provider": "all", "worker_id": None, "user_id": None},
            "settings": {},
            "ai_runtime_config": {"security": {"enabled": True}},
            "sections": {
                "providers": {
                    "available": True,
                    "providers": [],
                    "connection_summary": {},
                },
                "waha_infrastructure": {
                    "available": True,
                    "worker_summary": {},
                    "workers": [],
                },
                "waha_delivery": {
                    "available": True,
                    "fleet": [],
                    "sessions": [],
                    "summary": {},
                },
                "users": {"available": True, "users": []},
                "ingestion": {"available": True, "waha_inbox": {"current": {}}},
                "media": {"available": True},
                "guard_analysis": {"available": True},
                "notifications": {"available": True},
                "management": {"available": True},
                "ai_costs": {"available": True},
                "overview": {"available": True},
            },
        }

    async def snapshot(self, **kwargs):
        self.calls.append(kwargs)
        return {**self.payload, "period": kwargs.get("period", "24h")}

    async def live_analyzer_queue(self):
        self.calls.append({"live_analyzer_queue": True})
        return {
            "available": True,
            "generated_at": "2026-11-27T12:00:00+00:00",
            "channels": {
                "private": {"scheduled": 3, "ready": 2, "processing": 1, "retry": 0}
            },
        }

    async def ai_execution_history(self, **kwargs):
        self.calls.append(kwargs)
        return {
            "available": True,
            "items": [
                {
                    "execution_id": "invocation-1",
                    "component": "guard_security",
                    "provider": "openai",
                    "model": "gpt-6-luna",
                    "status": "success",
                    "estimated_cost_usd": 0.001,
                }
            ],
            "next_cursor": None,
        }

    async def user_detail(self, user_id: str):
        return {"available": True, "user": {"user_id": user_id, "first_name": "Shay"}}


class FakeGuardJudgesService:
    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []
        self.payload = {
            "period": "24h",
            "daily_cost_limit_usd": 10.0,
            "guards": {
                "security": {
                    "config": {
                        "enabled": False,
                        "sampling_rate": 0.25,
                        "provider": "openai",
                        "model": "gpt-5.4",
                        "reasoning_effort": "medium",
                        "timeout_seconds": 60,
                        "max_retries": 1,
                        "job_max_attempts": 2,
                        "langsmith_max_attempts": 3,
                        "snapshot_retention_days": 30,
                    },
                    "statistics": {},
                    "operations": {},
                }
            },
            "disagreements": [],
        }

    async def snapshot(self, **kwargs):
        self.calls.append(kwargs)
        return self.payload

    async def agreement_matrix(self, **kwargs):
        self.calls.append({"method": "agreement_matrix", **kwargs})
        return {
            "period": kwargs["period"],
            "matrices": {
                "security": {
                    "population": 2,
                    "population_basis": "latest_judge_evaluation_per_assessment",
                    "total": 1,
                    "reconciled_semantic_null": 1,
                    "cells": [
                        {
                            "analyzer_decision": "false",
                            "judge_decision": "false",
                            "count": 1,
                            "percent": 100.0,
                        }
                    ],
                    "excluded": [{"reason": "analyzer_operational_null", "count": 1}],
                },
                "exposure": {
                    "population": 0,
                    "population_basis": "latest_judge_evaluation_per_assessment",
                    "total": 0,
                    "reconciled_semantic_null": 0,
                    "cells": [],
                    "excluded": [],
                },
            },
        }

    async def evaluations(self, **kwargs):
        self.calls.append({"method": "evaluations", **kwargs})
        return {
            "items": [
                {
                    "evaluation_id": "00000000-0000-0000-0000-000000000001",
                    "assessment_id": "assessment-1",
                    "guard_type": "security",
                    "verdict": "incorrect",
                    "failure_categories": ["potential_false_negative"],
                }
            ],
            "next_cursor": None,
        }

    async def cognitive_evaluations(self, **kwargs):
        self.calls.append({"method": "cognitive_evaluations", **kwargs})
        return {
            "items": [
                {
                    "evaluation_id": "00000000-0000-0000-0000-000000000002",
                    "assessment_id": "assessment-2",
                    "situation_key": "S1",
                    "guard_type": "cognitive",
                    "analyzer_decision": "alert",
                    "judge_decision": "no_alert",
                    "responsible_stages": ["severity"],
                    "status": "completed",
                    "created_at": "2026-12-14T10:00:00Z",
                }
            ],
            "next_cursor": None,
        }

    async def cognitive_agreement_matrix(self, **kwargs):
        self.calls.append({"method": "cognitive_agreement_matrix", **kwargs})
        return {
            "period": kwargs["period"],
            "matrices": {
                "cognitive": {
                    "population": 1,
                    "total": 1,
                    "cells": [
                        {
                            "analyzer_decision": "alert",
                            "judge_decision": "no_alert",
                            "count": 1,
                            "percent": 100.0,
                        }
                    ],
                    "excluded": [],
                    "stage_agreement": {},
                    "coverage": {},
                }
            },
        }

    async def evaluation_detail(self, **kwargs):
        self.calls.append({"method": "evaluation_detail", **kwargs})
        if self.payload.get("deleted"):
            return None
        return {
            "evaluation_id": "00000000-0000-0000-0000-000000000001",
            "serialized_input": '{"messages":[{"id":"m1","text":"private"}]}',
            "analyzer_output": {"parent_should_know": False},
            "judge_result": {"verdict": "incorrect"},
            "langsmith_url": None,
            "human_reviews": [],
        }

    async def record_human_review(self, **kwargs):
        self.calls.append({"method": "record_human_review", **kwargs})
        # The real service validates the ground truth against the
        # evaluation's guard type; the fake mirrors that contract so the
        # route-level payload shape stays honest (422 on violations).
        if kwargs.get("ground_truth") is not None:
            error = validate_explicit_ground_truth(
                str(self.payload.get("guard_type", "security")),
                dict(kwargs["ground_truth"]),
            )
            if error is not None:
                raise ValueError(error)
        return not self.payload.get("deleted")


class FakeRegressionCandidatesService:
    """Static regression-candidates service for route-level tests."""

    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []
        self.payload: dict[str, object] = {}
        self.decisions_enabled = True

    async def outcome_for_evaluation(self, evaluation_id: str):
        self.calls.append(
            {"method": "outcome_for_evaluation", "evaluation_id": evaluation_id}
        )
        return {
            "evaluation_id": evaluation_id,
            "guard_type": "security",
            "status": "awaiting_approval",
            "status_reason": None,
            "human_ground_truth": {
                "decision": True,
                "category": None,
                "child_role": None,
                "source": "judge_correction",
            },
            "verdict": "judge_correct",
            "reviewed_at": "2026-12-14T10:00:00+00:00",
            "reviewer_user_id": "admin",
            "analyzer_decision": "false",
            "judge_decision": "true",
            "failure_categories": ["potential_false_negative"],
            "fingerprint": "abc123",
            "disposition": None,
        }

    async def process_submission(self, evaluation_id: str, *, session=None):
        self.calls.append(
            {"method": "process_submission", "evaluation_id": evaluation_id}
        )
        return await self.outcome_for_evaluation(evaluation_id)

    async def list_candidates(self, **kwargs):
        self.calls.append({"method": "list_candidates", **kwargs})
        if self.payload.get("error"):
            raise ValueError("invalid candidate status: bogus")
        return {
            "summary": {
                "awaiting_approval": 1,
                "approved": 0,
                "conflicts": 0,
                "in_gold": 0,
                "rejected_or_unavailable": 0,
            },
            "population": kwargs.get("population"),
            "total_matching": 1,
            "gold_source": {
                "available": True,
                "sha256": "deadbeef",
                "path": "tests/evaluation/guard/gold/canonical_v1.json",
            },
            "items": [
                {
                    "evaluation_id": "00000000-0000-0000-0000-000000000001",
                    "guard_type": "security",
                    "status": "awaiting_approval",
                    "reviewed_at": "2026-12-14T10:00:00+00:00",
                }
            ],
            "next_cursor": None,
        }

    async def candidate_detail(self, evaluation_id: str):
        self.calls.append(
            {"method": "candidate_detail", "evaluation_id": evaluation_id}
        )
        if self.payload.get("missing"):
            return None
        return {
            "evaluation_id": evaluation_id,
            "guard_type": "security",
            "status": "approved",
            "proposed_case": {"case_id": "investigation_abc"},
        }

    async def decide(self, **kwargs):
        self.calls.append({"method": "decide", **kwargs})
        if self.payload.get("decide_error"):
            raise ValueError("cannot decide a candidate without ground truth: none")
        if self.payload.get("missing"):
            return None
        return {
            "evaluation_id": kwargs["evaluation_id"],
            "guard_type": "security",
            "status": kwargs["decision"],
        }


class FakeErrorView:
    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []

    async def list_errors(self, **kwargs):
        self.calls.append(kwargs)
        return {
            "available": True,
            "errors": [
                {
                    "timestamp": "2026-11-27T11:00:00+00:00",
                    "subsystem": "waha_message_consumer",
                    "provider": "waha",
                    "user_id": None,
                    "worker_id": "session-1",
                    "category": "inbox_retryable",
                    "description": "boom",
                    "state": "retryable",
                    "attempt_count": 2,
                    "recovered": None,
                }
            ],
            "total_in_window": 1,
            "offset": 0,
            "limit": 50,
            "aggregates": [
                {
                    "subsystem": "waha_message_consumer",
                    "category": "inbox_retryable",
                    "count": 1,
                }
            ],
            "notes": "",
        }


def _client(
    service: FakeOperationsService,
    tokens: WaitingListTokenService,
    admin_user_ids: set[str] | None = None,
    ops_snapshot: FakeOpsSnapshot | None = None,
    error_view: FakeErrorView | None = None,
    judges: FakeGuardJudgesService | None = None,
    review_sampling: object | None = None,
    overview: object | None = None,
    candidates: object | None = None,
    estimation: object | None = None,
    incident_reviews: object | None = None,
    glide_studies: object | None = None,
) -> AsyncClient:
    app = FastAPI()
    app.include_router(
        build_guard_operations_router(
            service=service,
            token_service=tokens,
            admin_user_ids=admin_user_ids or set(),
            ops_center_service=ops_snapshot,
            ops_health_rules=OpsHealthRules() if ops_snapshot else None,
            ops_error_view=error_view,
            guard_judges_service=judges,
            guard_review_sampling=review_sampling,  # type: ignore[arg-type]
            guard_overview_service=overview,  # type: ignore[arg-type]
            guard_regression_candidates=candidates,  # type: ignore[arg-type]
            guard_quality_estimation=estimation,  # type: ignore[arg-type]
            guard_glide_studies=glide_studies,  # type: ignore[arg-type]
            incident_review_service=incident_reviews,  # type: ignore[arg-type]
        )
    )
    return AsyncClient(transport=ASGITransport(app=app), base_url="https://test")


class _FakeSession:
    async def __aenter__(self):  # type: ignore[no-untyped-def]
        return self

    async def __aexit__(self, *args: object) -> None:
        return None

    async def commit(self) -> None:
        return None

    async def rollback(self) -> None:
        return None


class _FakeSessionFactory:
    """Minimal async session factory for route-level fakes."""

    def __call__(self) -> _FakeSession:
        return _FakeSession()


class FakeReviewSamplingService:
    """Static representative-sampling service for route-level tests."""

    async def record_cognitive_exposure(self, **kwargs):
        self.exposure_calls = getattr(self, "exposure_calls", []) + [kwargs]

    def __init__(self) -> None:
        self.queue_calls: list[dict[str, object]] = []
        self.detail_calls: list[dict[str, object]] = []
        self.label_calls: list[dict[str, object]] = []
        # A minimal async context-manager session factory so the route's
        # atomic label+reconciliation transaction can run against the
        # fakes (no real database).
        self.session_factory = _FakeSessionFactory()
        self.queue_payload = {
            "items": [
                {
                    "sample_id": "11111111-1111-1111-1111-111111111111",
                    "guard_type": "security",
                    "status": "selected",
                    "evaluation_created_at": "2026-12-10T00:00:00+00:00",
                }
            ],
            "next_cursor": None,
            "stats": {
                "selected_pending": 1,
                "reviewed_true": 0,
                "reviewed_false": 0,
                "reviewed_insufficient_information": 0,
                "expired": 0,
                "not_selected": 2,
                "excluded": 0,
                "selected_total": 1,
                "reviewed": 0,
            },
        }
        self.blind_payload = {
            "sample_id": "11111111-1111-1111-1111-111111111111",
            "guard_type": "security",
            "status": "selected",
            "evaluation_created_at": "2026-12-10T00:00:00+00:00",
            "serialized_input": (
                '{"chat":{"type":"private"},"messages":['
                '{"id":"m1","sender":"Parent","text":"Please call me"}]}'
            ),
        }
        self.reveal_payload = {
            "sample_id": "11111111-1111-1111-1111-111111111111",
            "guard_type": "security",
            "status": "reviewed",
            "evaluation_created_at": "2026-12-10T00:00:00+00:00",
            "analyzer_decision": "true",
            "judge_decision": "true",
            "human_label": "true",
            "label_history": [],
        }

    async def queue(self, **kwargs):
        self.queue_calls.append(kwargs)
        return self.queue_payload

    async def sample_detail(self, **kwargs):
        self.detail_calls.append(kwargs)
        if not kwargs["sample_id"].startswith("11111111"):
            return None
        return self.blind_payload

    async def record_label(self, **kwargs):
        self.label_calls.append(kwargs)
        if kwargs["label"] not in ("true", "false", "insufficient_information"):
            raise ValueError("invalid human label")
        if not kwargs["sample_id"].startswith("11111111"):
            return None
        return self.reveal_payload


class FakeQualityEstimationService:
    """Static quality-estimation service for route-level tests."""

    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []
        self.payload: dict[str, object] = {
            "period": "24h",
            "since": "2026-12-13T12:00:00+00:00",
            "population_since": "2026-12-12T03:27:59+00:00",
            "guard_type": None,
            "guards": [
                {
                    "guard_type": "security",
                    "coverage": {"eligible_pairs": 5, "state": "unavailable"},
                    "estimate": {"state": "unavailable", "analyzer": {}, "judge": {}},
                }
            ],
        }

    async def estimates(self, **kwargs):
        self.calls.append(kwargs)
        return {**self.payload, "period": kwargs.get("period", "24h")}


async def test_quality_estimates_route_auth_and_validation() -> None:
    sessions = InMemoryWaitingListSessionRepository()
    tokens = WaitingListTokenService(sessions)
    session_id, _ = await tokens.issue(user_id="admin")
    estimation = FakeQualityEstimationService()
    service = FakeOperationsService()
    async with _client(
        service,
        tokens,
        admin_user_ids={"admin"},
        ops_snapshot=FakeOpsSnapshot(),
        estimation=estimation,
    ) as client:
        unauthorized = await client.get("/api/debug/guard/admin/quality-estimates")
        ok = await client.get(
            "/api/debug/guard/admin/quality-estimates",
            cookies={"wls": session_id},
        )
        bad_period = await client.get(
            "/api/debug/guard/admin/quality-estimates?period=bogus",
            cookies={"wls": session_id},
        )
        bad_guard = await client.get(
            "/api/debug/guard/admin/quality-estimates?guard_type=bogus",
            cookies={"wls": session_id},
        )
        filtered = await client.get(
            "/api/debug/guard/admin/quality-estimates?period=7d"
            "&guard_type=security&analyzer_prompt_version=baseline-b-v7-binary"
            "&judge_prompt_version=guard-security-judge-v5",
            cookies={"wls": session_id},
        )

    assert unauthorized.status_code == 401
    assert ok.status_code == 200
    assert ok.json()["guards"][0]["guard_type"] == "security"
    assert bad_period.status_code == 422
    assert bad_guard.status_code == 422
    assert filtered.status_code == 200
    # The default period is the quality-estimation default (all time,
    # clamped server-side to the bounded-window architecture cutover — the
    # review queue population).
    assert estimation.calls[0]["period"] == "all"
    assert estimation.calls[-1]["period"] == "7d"
    assert estimation.calls[-1]["guard_type"] == "security"
    assert estimation.calls[-1]["analyzer_prompt_version"] == "baseline-b-v7-binary"
    assert estimation.calls[-1]["judge_prompt_version"] == "guard-security-judge-v5"


async def test_review_label_returns_candidate_outcome() -> None:
    """A representative label submission returns the synchronous
    regression-candidate outcome (immediate-recalculation contract)."""
    sessions = InMemoryWaitingListSessionRepository()
    tokens = WaitingListTokenService(sessions)
    session_id, _ = await tokens.issue(user_id="admin")
    sampling = FakeReviewSamplingService()
    sampling.reveal_payload = {
        **sampling.reveal_payload,
        "evaluation_id": "00000000-0000-0000-0000-000000000001",
    }
    candidates = FakeRegressionCandidatesService()
    service = FakeOperationsService()
    async with _client(
        service,
        tokens,
        admin_user_ids={"admin"},
        ops_snapshot=FakeOpsSnapshot(),
        review_sampling=sampling,
        candidates=candidates,
    ) as client:
        response = await client.post(
            "/api/debug/guard/admin/review-samples/11111111-1111-1111-1111-111111111111/label",
            json={"label": "true"},
            cookies={"wls": session_id},
        )

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "reviewed"
    assert body["candidate"]["status"] == "awaiting_approval"
    assert body["candidate"]["human_ground_truth"]["decision"] is True
    assert any(
        call.get("method") == "process_submission"
        and call.get("evaluation_id") == "00000000-0000-0000-0000-000000000001"
        for call in candidates.calls
    )


async def test_regression_candidates_source_filter_passthrough() -> None:
    sessions = InMemoryWaitingListSessionRepository()
    tokens = WaitingListTokenService(sessions)
    session_id, _ = await tokens.issue(user_id="admin")
    candidates = FakeRegressionCandidatesService()
    service = FakeOperationsService()
    async with _client(
        service,
        tokens,
        admin_user_ids={"admin"},
        ops_snapshot=FakeOpsSnapshot(),
        candidates=candidates,
    ) as client:
        ok = await client.get(
            "/api/debug/guard/admin/regression-candidates?source=representative",
            cookies={"wls": session_id},
        )
        bad = await client.get(
            "/api/debug/guard/admin/regression-candidates?source=bogus",
            cookies={"wls": session_id},
        )

    assert ok.status_code == 200
    assert bad.status_code == 422
    assert candidates.calls[-1]["source"] == "representative"


async def test_operations_route_requires_session_and_serializes_activity() -> None:
    sessions = InMemoryWaitingListSessionRepository()
    tokens = WaitingListTokenService(sessions)
    session_id, _ = await tokens.issue(user_id="admin")
    service = FakeOperationsService()
    async with _client(service, tokens) as client:
        unauthorized = await client.get("/api/debug/guard/operations")
        response = await client.get(
            "/api/debug/guard/operations", cookies={"wls": session_id}
        )
        detail = await client.get(
            "/api/debug/guard/operations/assessment-1", cookies={"wls": session_id}
        )
        context = await client.get(
            "/api/debug/guard/operations/assessment-1/context",
            cookies={"wls": session_id},
        )
        page = await client.get("/debug/guard/operations")

    assert unauthorized.status_code == 401
    assert response.status_code == 200
    assert response.json()["analyses"][0]["decision"] == "yes"
    assert response.json()["summary"]["notifications"] == 1
    assert detail.status_code == 200
    assert context.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert page.status_code == 200
    assert "Echo Guard — Activity" in page.text
    assert "Confirmed notifications" in page.text
    assert "YES / NO / UNCERTAIN" in page.text
    assert "Uncertainty:" in page.text
    assert 'placeholder="Chat name"' in page.text


def test_admin_dashboard_javascript_parses_when_node_is_available() -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is unavailable")
    script = ADMIN_DASHBOARD_PAGE.split("<script>", 1)[1].split("</script>", 1)[0]
    result = subprocess.run(
        [node, "--check", "-"],
        check=False,
        input=script,
        text=True,
        capture_output=True,
    )
    assert result.returncode == 0, result.stderr
    startup = "loadSnapshot();loadErrors(false);loadJudges();loadAIHistory();syncTabsFromHash();"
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
    };
    globalThis.setInterval = () => 0;
    globalThis.setTimeout = () => 0;
    globalThis.clearTimeout = () => 0;
    """
    render = """
    renderLiveQueue({available: true, generated_at: '2026-12-25T12:00:00Z',
      channels: {private: {pending: 40, waiting: 11, processing: 13, locked: 2, retry: 14},
                 group: {pending: 71, waiting: 21, processing: 23, locked: 3, retry: 24},
                 newsletter: {pending: 102, waiting: 31, processing: 33, locked: 4, retry: 34}},
      total: {pending: 213, waiting: 63, processing: 69, locked: 9, retry: 72}});
    const live = elements.get('live-queue-body').innerHTML;
    if (!live.includes('Newsletter') || !live.includes('<td>33</td>') ||
        !live.includes('<td>69</td>') || !live.includes('Processing')) {
      throw new Error('live queue channel/status totals did not render');
    }
    if (!live.includes('<th>Channel</th><th>Waiting</th><th>Processing</th><th>Locked</th><th>Retry</th>') ||
        live.includes('<th>Pending</th>') || live.includes('<td>213</td>') ||
        (live.match(/<td>/g) || []).length !== 16 ||
        !live.includes('<td>63</td>') || !live.includes('<td>9</td>') ||
        !live.includes('<td>72</td>')) {
      throw new Error('live queue must show exactly four mutually exclusive status columns');
    }
    renderLiveQueue(null);
    if (elements.get('live-queue-body').innerHTML.includes('<td>33</td>')) {
      throw new Error('live queue displayed stale counts after failure');
    }
    renderGuard({
      available: true,
      security: {committed: 1, parent_should_know_true: 1, parent_should_know_false: 0, parent_should_know_null: 0},
      exposure: {committed: 1, significant_true: 1, significant_false: 0, significant_null: 0},
      wfm: {committed: 1, waiting_for_me: 1, not_waiting_for_me: 0, uncertain: 0},
      security_versions: [], exposure_versions: [], wfm_versions: [],
      security_roles: [], exposure_categories: [], decision_trends: [],
      analysis_events: [], ai_execution_metrics: [], scheduled: {}, notes: ''
    }, {}, {});
    const html = elements.get('guard').innerHTML;
    if (!html.includes('parent_should_know=true') ||
        !html.includes('significant_exposure=true') ||
        !html.includes('waiting_for_me')) {
      throw new Error('native analyzer decision distributions did not render');
    }
    renderIngestion({
      available: true,
      waha_inbox: {
        period: {}, current: {}, batch_delivery: {}, latency: {}, rejected: {},
        edit_outcomes: [
          {outcome: 'applied', count: 3},
          {outcome: 'edit_encrypted', count: 2}
        ],
        edit_retry_exhausted: 1,
        notes: ''
      },
      baileys_inbox: {},
      trends: {}
    });
    const ingestion = elements.get('ingestion').innerHTML;
    if (!ingestion.includes('Edit outcomes (window)') ||
        !ingestion.includes('edit_encrypted') ||
        !ingestion.includes('UNRESOLVED EVIDENCE') ||
        !ingestion.includes('Retry-exhausted edits') ||
        !ingestion.includes('<b>1</b>') ||
        !ingestion.includes('<td class="num">2</td>')) {
      throw new Error('edit outcome diagnostics did not render in the ingestion panel');
    }
    renderJudges({
      guards: {
        security: {config: {enabled: true, sampling_rate: 1, provider: 'openai', model: 'gpt-5.4'}, statistics: {eligible_assessments: 1, evaluated_assessments: 1, correct_count: 0, incorrect_count: 1, uncertain_count: 0, correct_percent: 0, incorrect_percent: 100, uncertain_percent: 0, potential_false_negatives: 1, potential_false_positives: 0, failure_categories: {potential_false_negative: 1}}, operations: {}},
        exposure: {config: {enabled: true, sampling_rate: 1, provider: 'openai', model: 'gpt-5.4'}, statistics: {}, operations: {}}
      },
      daily_budget_utilization: {},
      daily_cost_limit_usd: 10,
      verdict_trends: [],
      disagreements: []
    });
    const judgeCards = elements.get('judge-security').innerHTML;
    if (!judgeCards.includes('judge-drill') ||
        !judgeCards.includes('potential_false_negative') ||
        !judgeCards.includes('correct')) {
      throw new Error('judge verdict and failure-category controls are not clickable');
    }
    renderJudgeInvestigation({
      evaluation_id: 'evaluation-1',
      assessment_id: 'assessment-1',
      guard_type: 'security',
      serialized_input: JSON.stringify({
        monitored_child: {name: 'Ari', role: 'child'},
        chat: {type: 'group'},
        window: {start: '2026-11-30T00:00:00Z', end: '2026-11-30T01:00:00Z'},
        messages: [
          {id: 'm1', sender: 'Ari', text: 'first'},
          {id: 'm2', sender: 'Parent', text: 'second'}
        ]
      }),
      analyzer_output: {parent_should_know: false, child_role: 'target', reason: 'analyzer reason', evidence_message_ids: ['m1']},
      judge_result: {verdict: 'incorrect', explanation: 'judge explanation', evidence_message_ids: ['m1', 'm2'], failure_categories: ['potential_false_negative'], expected_correction: {decision: true, child_role: 'target', evidence_message_ids: ['m2']}},
      status: 'completed',
      human_reviews: [],
      langsmith_url: null
    });
    const detail = elements.get('judge-investigation-body').innerHTML;
    if (!detail.includes('class="judge-message both"') ||
        !detail.includes('class="judge-message judge-only"') ||
        !detail.includes('Judge evidence — missed by analyzer') ||
        !detail.includes('judge explanation') ||
        !detail.includes('2026-11-30T00:00:00Z')) {
      throw new Error('persisted investigation comparison/context did not render');
    }
    renderJudgeAgreement({matrices: {
      security: {population: 4, population_basis: 'latest_judge_evaluation_per_assessment', total: 2, reconciled_semantic_null: 1, sample_missing: 1, cells: [
        {analyzer_decision: 'true', judge_decision: 'true', count: 1, percent: 50, sample_selected: 2, sample_reviewed: 1},
        {analyzer_decision: 'false', judge_decision: 'false', count: 1, percent: 50, sample_selected: 0, sample_reviewed: 0}
      ], excluded: [
        {reason: 'analyzer_operational_null', count: 1},
        {reason: 'judge_null_correction', count: 2, analyzer_decisions: {true: 1, false: 1}}
      ]},
      exposure: {population: 0, total: 0, cells: [], excluded: []}
    }});
    const agreement = elements.get('judge-agreement').innerHTML;
    if (!agreement.includes('data-agreement-cell') ||
        !agreement.includes('class="agreement-cell agreement"') ||
        !agreement.includes('class="agreement-cell disagreement"') ||
        agreement.includes('data-judge-decision="null"') ||
        !agreement.includes('paired binary evaluations · population: 4 latest judge evaluations') ||
        !agreement.includes('paired coverage: 50.0%') ||
        !agreement.includes('Historical semantic-null decisions counted as false (reporting layer only): 1') ||
        !agreement.includes('Excluded, never counted as false (select a reason or analyzer decision to inspect)') ||
        !agreement.includes('data-exclusion-drill') ||
        !agreement.includes('data-exclusion-reason="analyzer_operational_null"') ||
        !agreement.includes('<b>2</b> judge_null_correction') ||
        !agreement.includes('data-exclusion-reason="judge_null_correction" data-analyzer-decision="true"') ||
        !agreement.includes('1 analyzer=true') ||
        !agreement.includes('1 analyzer=false') ||
        !agreement.includes('Sampling coverage: 1 population evaluations not yet processed by the sampling sweep') ||
        !agreement.includes('sample: 2 selected · 1 reviewed') ||
        !agreement.includes('Analyzer ↓ / Judge →')) {
      throw new Error('binary agreement matrix cells, exclusions, or sampling counts did not render');
    }
    state.reviewSamples = [
      {sample_id: 'sample-1', guard_type: 'security', status: 'selected', evaluation_created_at: '2026-12-10T00:00:00+00:00'},
      {sample_id: 'sample-2', guard_type: 'exposure', status: 'reviewed', evaluation_created_at: '2026-12-09T00:00:00+00:00', analyzer_decision: 'true', judge_decision: 'false', human_label: 'true', reviewed_at: '2026-12-10T01:00:00+00:00'}
    ];
    renderReviewSamples({
      items: state.reviewSamples,
      next_cursor: null,
      stats: {selected_pending: 1, reviewed: 1, reviewed_true: 1, reviewed_false: 0, reviewed_insufficient_information: 0, expired: 0, not_selected: 2, excluded: 0, selected_total: 2}
    });
    const sampleList = elements.get('review-sample-list').innerHTML;
    const sampleStats = elements.get('review-sample-stats').innerHTML;
    if (!sampleList.includes('hidden until labeled') ||
        !sampleList.includes('data-review-sample-id="sample-1"') ||
        !sampleStats.includes('expiration is a review outcome') ||
        !sampleStats.includes('Selected · total')) {
      throw new Error('representative review queue or stats did not render');
    }
    guardReviewRenderDetail({sample_id: 'sample-1', guard_type: 'security', status: 'selected', evaluation_created_at: '2026-12-10T00:00:00+00:00', serialized_input: JSON.stringify({chat: {type: 'private'}, messages: [{id: 'm1', sender: 'Parent', text: 'Please call me'}]})}, $('review-sample-detail-body'), null);
    const blind = elements.get('review-sample-detail-body').innerHTML;
    if (!blind.includes('Blind representative review') ||
        !blind.includes('data-review-label="true"') ||
        !blind.includes('Please call me') ||
        blind.includes('Analyzer decision')) {
      throw new Error('blind representative review did not render the conversation with label controls only');
    }
    // Optional auxiliary labels are offered BEFORE the reveal, scoped to
    // the guard type's contract (Security: category + child role).
    if (!blind.includes('Optional auxiliary labels') ||
        !blind.includes('data-review-aux-category') ||
        !blind.includes('data-review-aux-child-role') ||
        !blind.includes('regression candidates only')) {
      throw new Error('blind review must offer the optional auxiliary labels before the reveal');
    }
    if (!blind.includes('<option value="bullying"') || !blind.includes('<option value="target"')) {
      throw new Error('auxiliary selects must carry the Security category and child-role options');
    }
    guardReviewRenderDetail({sample_id: 'sample-1b', guard_type: 'newsletter', status: 'selected', evaluation_created_at: '2026-12-10T00:00:00+00:00', serialized_input: '{}'}, $('review-sample-detail-body'), null);
    const newsletterBlind = elements.get('review-sample-detail-body').innerHTML;
    if (newsletterBlind.includes('data-review-aux-child-role') || !newsletterBlind.includes('data-review-aux-category')) {
      throw new Error('newsletter auxiliary labels are category-only');
    }
    guardReviewRenderDetail({sample_id: 'sample-2', guard_type: 'exposure', status: 'reviewed', evaluation_created_at: '2026-12-09T00:00:00+00:00', analyzer_decision: 'true', judge_decision: 'false', analyzer_model: 'a', judge_model: 'j', inclusion_probability: 1, sampling_policy_version: 'stratified-v1:ff=1.0', human_label: 'true', reviewed_at: '2026-12-10T01:00:00+00:00', auxiliary_labels: {category: 'bullying'}, label_history: [{human_label: 'true', reviewer_user_id: 'admin', reviewed_at: '2026-12-10T01:00:00+00:00', auxiliary_labels: {category: 'bullying'}}], evaluation_id: 'evaluation-2', serialized_input: '{}'}, $('review-sample-detail-body'), null);
    const reveal = elements.get('review-sample-detail-body').innerHTML;
    if (!reveal.includes('Representative review · labeled') ||
        !reveal.includes('Analyzer decision') ||
        !reveal.includes('stratified-v1:ff=1.0') ||
        !reveal.includes('data-open-evaluation="evaluation-2"') ||
        !reveal.includes('PostgreSQL remains authoritative for corrected labels')) {
      throw new Error('revealed representative review did not render decisions, policy, or history');
    }
    if (!reveal.includes('Auxiliary labels') || !reveal.includes('category bullying')) {
      throw new Error('the current auxiliary labels must render after the reveal');
    }
    guardReviewRenderDetail({sample_id: 'sample-3', status: 'expired'}, $('review-sample-detail-body'), null);
    const expired = elements.get('review-sample-detail-body').innerHTML;
    if (!expired.includes('expired') || !expired.includes('not a reversal')) {
      throw new Error('expired representative review did not explain that expiration is a review outcome');
    }
    activateTab('pane-costs-performance');
    if (elements.get('pane-system-health').hidden !== true ||
        elements.get('pane-costs-performance').hidden !== false ||
        elements.get('tab-costs-performance').className !== 'tab active' ||
        elements.get('tab-costs-performance').attrs['aria-selected'] !== 'true' ||
        elements.get('tab-system-health').attrs['aria-selected'] !== 'false') {
      throw new Error('tab activation does not toggle pane visibility or aria-selected');
    }
    elements.get('q').value = 'dana';
    activateTab('pane-errors-incidents');
    activateTab('pane-system-health');
    if (elements.get('q').value !== 'dana') {
      throw new Error('switching tabs must not reset panel filters');
    }
    let anchorScrolled = false;
    document.getElementById('ai-history').closest = selector =>
      selector === '[role="tabpanel"]' ? {id: 'pane-costs-performance'} : null;
    document.getElementById('ai-history').scrollIntoView = () => {anchorScrolled = true};
    globalThis.location = {hash: '#ai-history'};
    syncTabsFromHash();
    if (elements.get('pane-costs-performance').hidden !== false || !anchorScrolled) {
      throw new Error('legacy anchor did not activate its tab and scroll to its target');
    }
    activateTab('pane-errors-incidents');
    let workersScrolled = false;
    document.getElementById('workers').closest = selector =>
      selector === '.panel' ? {scrollIntoView: () => {workersScrolled = true}} : null;
    listeners.click({target: {closest(selector) {
      return selector === '.issue[data-user],.issue[data-worker]'
        ? {dataset: {worker: 'waha-1'}} : null;
    }}});
    if (elements.get('pane-system-health').hidden !== false || !workersScrolled) {
      throw new Error('attention issue did not reveal the System Health tab and workers panel');
    }
    renderIssues({issues:[{category:'waha_release_available',severity:'warning',
      subsystem:'waha_upgrade_monitor',message:'New WAHA release available'}]});
    if (!elements.get('issues').innerHTML.includes('data-upgrade-monitor="true"') ||
        !elements.get('issues').innerHTML.includes('WAHA release available')) {
      throw new Error('WAHA release warning did not render independently of user failures');
    }
    renderIssues({issues:[{category:'whatsapp_registry_changed',severity:'warning',
      subsystem:'waha_upgrade_monitor',message:'Registry changed'}]});
    if (!elements.get('issues').innerHTML.includes('data-upgrade-monitor="true"') ||
        !elements.get('issues').innerHTML.includes('WhatsApp registry version changed')) {
      throw new Error('registry warning did not independently render');
    }
    renderWahaUpgrade({available:true, latest:{checked_at:'2026-12-25T02:32:56Z',
      observation:{whatsapp:{version:null,error:'HTTPStatusError'},
        wppconnect:{version:'2.3000.1060740457-alpha',changed:true},waha_release:{version:'2026.11.1'}}},
      history:[{checked_at:'2026-12-25T02:32:56Z',active_failures:0,new_failures:0,
        observation:{whatsapp:{},waha_release:{}}}]});
    const monitor = elements.get('waha-upgrade-body').innerHTML;
    if (!monitor.includes('WhatsApp Web: Unknown') ||
        !monitor.includes('2.3000.1060740457-alpha (changed)') ||
        !monitor.includes('WPPConnect registry')) {
      throw new Error('registry and live version must render separately including old history');
    }
    activateTab('pane-errors-incidents');
    let monitorScrolled = false;
    document.getElementById('waha-upgrade-monitor').scrollIntoView = () => {monitorScrolled = true};
    listeners.click({target: {closest(selector) {
      return selector === '.issue[data-upgrade-monitor]' ? {dataset: {upgradeMonitor:'true'}} : null;
    }}});
    if (elements.get('pane-system-health').hidden !== false || !monitorScrolled) {
      throw new Error('WAHA upgrade warning did not open the monitor panel');
    }
    let requested = '';
    let scrolled = false;
    document.getElementById('judge-evaluation-browser').scrollIntoView = () => {scrolled = true};
    globalThis.fetch = async url => {
      requested = String(url);
      return {ok: true, json: async () => ({items: [
        {evaluation_id: 'evaluation-1', assessment_id: 'assessment-1', guard_type: 'security',
         created_at: '2026-11-30T00:00:00+00:00', status: 'completed', analyzer_model: 'gpt-6-luna',
         judge_model: 'gpt-5.4', verdict: 'incorrect', failure_categories: ['potential_false_negative'],
         analyzer_decision: 'false', judge_decision: 'true', analyzer_null_kind: 'semantic'}
      ], next_cursor: null})};
    };
    (async () => {
      await loadJudgeEvaluations({guard_type: 'security', verdict: 'incorrect'});
      if (!requested.includes('verdict=incorrect') || !scrolled ||
          elements.get('judge-evaluation-browser').hidden) {
        throw new Error('filtered evaluation results did not open or scroll into view');
      }
      const list = elements.get('judge-evaluation-list').innerHTML;
      if (!list.includes('(semantic null → false)')) {
        throw new Error('reconciled semantic-null evaluation did not render its marker');
      }
      elements.get('judge-verdict-filter').value = 'incorrect';
      elements.get('judge-category-filter').value = 'potential_false_negative';
      listeners.click({target: {closest(selector) {
        return selector === '[data-agreement-cell]' ? {dataset: {
          guardType: 'security', analyzerDecision: 'false', judgeDecision: 'false'
        }} : null;
      }}});
      await new Promise(resolve => setImmediate(resolve));
      if (!requested.includes('analyzer_decision=false') ||
          !requested.includes('judge_decision=false') ||
          !requested.includes('verdict=incorrect') ||
          !requested.includes('failure_category=potential_false_negative')) {
        throw new Error('agreement cell did not drill into its filtered evaluation examples');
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


async def test_admin_page_is_echo_operations_center() -> None:
    sessions = InMemoryWaitingListSessionRepository()
    tokens = WaitingListTokenService(sessions)
    service = FakeOperationsService()
    async with _client(service, tokens) as client:
        page = await client.get("/debug/guard/admin")

    assert page.status_code == 200
    assert page.headers["cache-control"] == "no-store"
    assert "Echo Operations Center" in page.text
    assert "Provider health" in page.text
    assert "WAHA infrastructure" in page.text
    assert "Per-user monitoring health" in page.text
    assert "Recent errors and operational incidents" in page.text
    assert "Guard Judges" in page.text
    assert "AI Intelligence Center" in page.text
    assert 'id="ai-analyzers"' in page.text
    assert 'id="ai-history"' in page.text
    assert 'id="judge-period"' in page.text
    assert 'id="judge-category-filter"' in page.text
    assert "No incorrect or uncertain judge verdicts match these filters" in page.text
    assert "Human-confirmed correctness is unavailable" in page.text
    assert "Judge explanation" not in page.text
    assert "Expected correction" not in page.text
    assert "parent_should_know=true" in page.text
    assert "semantic / operational uncertainty" in page.text
    # No fake metrics in the shipped page.
    assert "lorem" not in page.text.lower()


def test_admin_page_desktop_refactor_structure() -> None:
    """Desktop refactor: summary band, attention section, client-side user
    filters, right-side detail drawer, and worker CPU / RAM resource usage
    columns next to worker health — all on the existing data contract."""
    lowered = ADMIN_DASHBOARD_PAGE.lower()
    for needle in (
        "attention required",
        'id="health"',
        "users needing attention",
        "healthy monitoring",
        "available capacity",
        "pending / failed commands",
        'id="drawer"',
        'id="q"',
        'id="view"',
        'id="pfilter"',
        "needs attention",
        "vm_cpu_percent",
        "vm_ram_total_bytes",
    ):
        assert needle in lowered
    # Wide tables scroll inside their wrapper, never the page: the page
    # container has no max-width cap and tables live in overflow wrappers.
    squashed = ADMIN_DASHBOARD_PAGE.replace(" ", "").replace("\n", "")
    assert "max-width:1440px" not in squashed
    assert ".table-wrap{overflow-x:auto" in squashed
    # Existing health classifications are reused, relabeled client-side only.
    # Worker conditions are DISTINCT (offline / degraded / unassigned /
    # starting), never one collapsed "Worker down".
    for classification in (
        "connected_processing",
        "worker_offline",
        "worker_degraded",
        "worker_unassigned",
        "worker_starting",
        "awaiting_pairing",
        "ingestion_backlog",
    ):
        assert classification in lowered
    # Delivery health is presented independently of worker and connection
    # health, with its own distinct classifications (terminal parked /
    # retrying / recovered history / unknown telemetry).
    for classification in ("terminal", "retrying", "recovered", "delivery_state"):
        assert classification in lowered
    assert "agent_delivery_parked" in lowered
    assert "agent_delivery_retrying" in lowered
    assert "agent_delivery_scan_error" in lowered


def test_admin_page_labels_connection_attention_issues() -> None:
    """Confirmed connection failures render as red (critical) Attention
    Required issues and connection_unverified / initial pairing as
    yellow warnings: the categories carry human labels (the
    users-table classification vocabulary plus the connecting-stale
    escalation), and the removed duplicate alerts (client-side pairing
    row, fleet upgrade count) stay gone — one alert per failure."""
    page = ADMIN_DASHBOARD_PAGE
    assert "disconnected:'Disconnected'" in page
    assert "awaiting_pairing:'Re-pairing required'" in page
    assert "initial_pairing:'Initial pairing'" in page
    assert "connecting_stale:'Reconnect stalled'" in page
    assert "connection_unverified:'Unverified socket'" in page
    # Critical severity is the red error styling in the existing issue
    # infrastructure (issue + pill classes), reused as-is.
    assert ".issue.critical{" in page
    assert ".pill.critical," in page
    # The former client-side pairing-count row and the fleet-level
    # upgrade-required count were replaced by the per-user errors.
    assert "users_awaiting_pairing" not in page
    assert "pairing-issue" not in page
    assert "waha_upgrade_required" not in page


def test_admin_page_four_section_structure() -> None:
    """Four-section layout: global band + attention panel above an accessible
    tab bar, and every existing panel moved verbatim into exactly one tab
    pane. Deep-link anchors resolve through the panes."""
    page = ADMIN_DASHBOARD_PAGE
    panes = (
        "pane-system-health",
        "pane-ai-quality",
        "pane-costs-performance",
        "pane-errors-incidents",
    )
    positions = {pane: page.index(f'id="{pane}"') for pane in panes}
    assert (
        positions["pane-system-health"]
        < positions["pane-ai-quality"]
        < positions["pane-costs-performance"]
        < positions["pane-errors-incidents"]
    )
    tablist = page.index('role="tablist"')
    assert (
        page.index('id="attention-panel"') < tablist < positions["pane-system-health"]
    )
    assert page.count('<button type="button" role="tab"') == 4
    assert 'aria-selected="true">System Health<' in page
    for pane in panes:
        assert f'<section class="tab-pane" id="{pane}" role="tabpanel"' in page
    # The old "AI Intelligence" anchor nav is replaced by the tab bar; the
    # section it pointed at is preserved inside its pane.
    assert 'aria-label="AI Intelligence Center"' not in page
    assert "AI Intelligence Center" in page

    def region(pane: str) -> str:
        start = positions[pane]
        later = [pos for pos in positions.values() if pos > start]
        return page[start : min(later) if later else len(page)]

    for needle in (
        "WAHA infrastructure",
        "WAHA delivery health",
        "Per-user monitoring health",
        "Message ingestion and processing",
        "Provider health",
        "Media AI execution health",
        "Parent notification delivery",
        "WAHA session management and onboarding",
        'id="workers"',
        'id="waha-delivery-summary"',
        'id="waha-delivery-sessions"',
        'id="users"',
        'id="providers"',
        'id="media"',
        'id="notifications"',
        'id="management"',
    ):
        assert needle in region("pane-system-health"), needle
    for needle in (
        'id="ai-analyzers"',
        'id="ai-funnel"',
        'id="guard-judges"',
        'id="judge-agreement"',
        'id="judge-evaluation-browser"',
        'id="judge-investigation"',
    ):
        assert needle in region("pane-ai-quality"), needle
    for needle in ('id="ai-center"', 'id="ai-cost-panel"', 'id="ai-history"'):
        assert needle in region("pane-costs-performance"), needle
    for needle in (
        "Recent errors and operational incidents",
        'id="errors"',
        'id="err-aggregates"',
    ):
        assert needle in region("pane-errors-incidents"), needle
    # Panels moved, not duplicated.
    for unique_id in (
        "workers",
        "users",
        "providers",
        "media",
        "notifications",
        "management",
        "guard",
        "ai-center",
        "ai-cost-panel",
        "ai-history",
        "errors",
        "judge-agreement",
    ):
        assert page.count(f'id="{unique_id}"') == 1, unique_id
    # Global elements stay outside the panes.
    assert page.index('<aside id="drawer"') < page.index("<main")
    assert 'id="period"' in page and 'id="refresh"' in page


def test_admin_page_cognitive_performance_panel_renders() -> None:
    """Cognitive Analyzer is the primary presentation in cognitive modes: one
    prominent performance panel (KPI cards, phase-grouped stage bars with a
    metric switcher, colored policy outcomes with requires review counted
    once and technical failures separate, detail in collapsibles) replacing
    the three merged panels, with the legacy Security/Exposure analyzer
    surfaces hidden."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is unavailable")
    script = ADMIN_DASHBOARD_PAGE.split("<script>", 1)[1].split("</script>", 1)[0]
    result = subprocess.run(
        [node, "--check", "-"],
        check=False,
        input=script,
        text=True,
        capture_output=True,
    )
    assert result.returncode == 0, result.stderr
    startup = "loadSnapshot();loadErrors(false);loadJudges();loadAIHistory();syncTabsFromHash();"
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
          hidden: false,
          setAttribute(name, value) {this.attrs[name] = value;},
          focus() {},
          scrollIntoView() {},
          closest() {return null;},
          querySelector() {return {textContent: ''};},
        });
        return elements.get(id);
      },
      querySelectorAll() {return [];},
      addEventListener(type, callback) {listeners[type] = callback;},
    };
    globalThis.setInterval = () => 0;
    globalThis.setTimeout = () => 0;
    globalThis.clearTimeout = () => 0;
    """
    render = """
    render({
      generated_at: '2026-12-21T10:00:00Z', period: '24h',
      filters: {provider: 'all'},
      ai_runtime_config: {active_mode: 'cognitive', cognitive: {
        enabled: true, shadow: false, model: 'gpt-6-luna',
        analyzer_version: 'cognitive-v1-hebrew-draft', prompt_version: 'cognitive-v1-hebrew-draft',
        package_revision: '979a50c', prompt_hashes: {discovery: 'abc123def', parent_draft: '789abc'},
        prompt_sha256: 'manifest-sha', timeout_seconds: 300, max_calls_per_batch: 250, max_concurrency: 8}},
      sections: {
        overview: {available: false}, waha_infrastructure: {available: false},
        users: {available: false}, providers: {available: false}, ingestion: {available: false},
        media: {available: false}, management: {available: false}, notifications: {available: false},
        guard_analysis: {available: true, scheduled: {scheduled: 6, overdue: 1, significantly_overdue: 0, oldest_pending_since: null}},
        ai_costs: {available: true, cognitive_breakdown: {
          batches: {batches: 42, failed_batches: 2, requires_review_batches: 4,
                    batch_latency_p50_ms: 9800, batch_latency_p95_ms: 13600},
          model_calls: 517, calls_per_batch: 12.31,
          per_stage: [
            {stage: 'discovery', model: 'gpt-6-luna', calls: 42, input_tokens: 159600,
             cached_tokens: null, output_tokens: 9240, cost_usd: 0.0176,
             latency_avg_ms: 1740, latency_p95_ms: 2210, errors: 0, unknown_token_calls: 0},
            {stage: 'harm_identification', model: 'gpt-6-luna', calls: 47, input_tokens: 249100,
             cached_tokens: null, output_tokens: 7520, cost_usd: 0.0243,
             latency_avg_ms: 2180, latency_p95_ms: 3120, errors: 1, unknown_token_calls: 0},
            {stage: 'parent_draft', model: 'gpt-6-luna', calls: 14, input_tokens: 85400,
             cached_tokens: null, output_tokens: 3360, cost_usd: 0.0168,
             latency_avg_ms: 4120, latency_p95_ms: 5240, errors: 0, unknown_token_calls: 0},
          ],
          by_model: [{model: 'gpt-6-luna', calls: 517, cost_usd: 1.2842}],
          by_channel: [{channel: 'private', calls: 322, cost_usd: 0.81}],
          daily: [{day: '2026-12-21T00:00:00Z', calls: 517, cost_usd: 1.2842, input_tokens: 494100, output_tokens: 20120}],
          stage_errors: [{stage: 'harm_identification', errors: 1, cost_usd: 0.02}],
          outcomes: [
            {status: 'ready', policy_decision: 'alert', count: 12},
            {status: 'ready', policy_decision: 'no_alert', count: 24},
            {status: 'requires_review', policy_decision: 'review', count: 4},
            {status: 'unresolved', policy_decision: 'unresolved', count: 2},
          ],
          failure_codes: [{failure_code: 'pipeline_failure', count: 2}],
        }},
      },
    });
    const perf = elements.get('cognitive-performance-body').innerHTML;
    // KPI cards: batches, calls per batch, P50-labeled latency (never "avg"),
    // total cost, technical failure rate.
    if (!perf.includes('Analyzed batches') || !perf.includes('<strong>42</strong>') ||
        !perf.includes('Calls per batch') || !perf.includes('12.3') ||
        !perf.includes('End-to-end latency') || !perf.includes('P50 (median)') ||
        !perf.includes('P95 13.6s') ||
        perf.includes('Avg / p95') ||
        !perf.includes('Total cost') || !perf.includes('$0.0587') ||
        !perf.includes('Technical failure rate') || !perf.includes('4.8%')) {
      throw new Error('cognitive performance KPI cards are missing or mislabeled');
    }
    // All ten stages in execution order, grouped by the four phases.
    const chart = elements.get('cognitive-stage-chart').innerHTML;
    for (const stage of ['Situation Discovery', 'Latest Mapping', 'Previous Mapping', 'Identity',
                         'Reality', 'Communication Mode', 'Harm Identification', 'Severity',
                         'Likelihood', 'Parent Message']) {
      if (!chart.includes(stage)) throw new Error('stage ' + stage + ' missing from the chart');
    }
    const order = chart.indexOf('Situation Discovery') < chart.indexOf('Latest Mapping') &&
      chart.indexOf('Latest Mapping') < chart.indexOf('Previous Mapping') &&
      chart.indexOf('Previous Mapping') < chart.indexOf('Identity') &&
      chart.indexOf('Identity') < chart.indexOf('Parent Message');
    if (!order) throw new Error('stages must render in execution order');
    for (const phase of ['Perceive', 'Understand', 'Reason', 'Act']) {
      if (!chart.includes('>' + phase + '<')) throw new Error('phase ' + phase + ' missing');
    }
    // Metric switcher: calls (default), then cost, latency and error rate.
    for (const metric of ['data-metric="calls"', 'data-metric="cost"', 'data-metric="avg"',
                          'data-metric="p95"', 'data-metric="err"']) {
      if (!perf.includes(metric)) throw new Error('metric switcher missing ' + metric);
    }
    if (!chart.includes('>42</span>') && !chart.includes('>42<')) {
      throw new Error('call counts must render in the chart');
    }
    setCognitiveStageMetric('cost');
    if (!elements.get('cognitive-stage-chart').innerHTML.includes('$0.0176')) {
      throw new Error('switching the metric to cost must re-render the chart with cost values');
    }
    setCognitiveStageMetric('err');
    if (!elements.get('cognitive-stage-chart').innerHTML.includes('2.1%')) {
      throw new Error('error-rate metric must render errors / calls');
    }
    setCognitiveStageMetric('calls');
    // Policy outcomes: distinct colors, requires review exactly once,
    // technical failures kept separate.
    if (perf.split('Requires review · semantic uncertainty').length !== 2 ||
        perf.includes('Requires review (policy)') || perf.includes('Requires review (status)')) {
      throw new Error('requires review must be presented exactly once');
    }
    if (!perf.includes('oc-alert') || !perf.includes('oc-noalert') || !perf.includes('oc-review') ||
        !perf.includes('oc-tech') || !perf.includes('Unresolved (technical)') ||
        !perf.includes('Partial alert') || !perf.includes('Invalid draft')) {
      throw new Error('policy outcome and technical failure chips did not render distinctly');
    }
    // Detail tables and prompt hashes stay available in collapsibles.
    for (const detail of ['Frozen prompt sha256', 'abc123def', 'Per-stage detail table',
                         'Unknown-token calls', 'Cost distribution across models',
                         'Technical failure detail']) {
      if (!perf.includes(detail)) throw new Error('collapsible detail missing: ' + detail);
    }
    // Cognitive mode hides the legacy Security/Exposure presentation.
    if (elements.get('ai-funnel').hidden !== true ||
        elements.get('judge-security-col').hidden !== true ||
        elements.get('judge-exposure-col').hidden !== true ||
        elements.get('judge-newsletter-col').hidden !== false) {
      throw new Error('legacy analyzer panels must be hidden in cognitive mode');
    }
    const analyzers = elements.get('guard').innerHTML;
    if (analyzers.includes('Security Guard') || analyzers.includes('Exposure Guard')) {
      throw new Error('legacy Security/Exposure analyzer cards must not render in cognitive mode');
    }
    if (!analyzers.includes('Newsletter Guard') || !analyzers.includes('Waiting For Me')) {
      throw new Error('Newsletter and WFM analyzers must keep rendering in cognitive mode');
    }
    if (judgeAgreementState.guards.join(',') !== 'newsletter') {
      throw new Error('agreement matrices must restrict to the newsletter guard');
    }
    // Legacy modes keep the full legacy presentation.
    render({generated_at: '2026-12-21T10:00:00Z', period: '24h', filters: {provider: 'all'},
      ai_runtime_config: {active_mode: 'legacy'}, sections: {
        overview: {available: false}, waha_infrastructure: {available: false},
        users: {available: false}, providers: {available: false}, ingestion: {available: false},
        media: {available: false}, management: {available: false}, notifications: {available: false},
        guard_analysis: {available: true, scheduled: {}}, ai_costs: {available: false}}});
    if (elements.get('ai-funnel').hidden !== false ||
        elements.get('judge-security-col').hidden !== false ||
        judgeAgreementState.guards.join(',') !== 'security,exposure,newsletter' ||
        !elements.get('cognitive-performance-body').innerHTML.includes('not active')) {
      throw new Error('legacy mode must restore the full legacy presentation');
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


async def test_admin_session_forwards_admin_scope() -> None:
    sessions = InMemoryWaitingListSessionRepository()
    tokens = WaitingListTokenService(sessions)
    session_id, _ = await tokens.issue(user_id="admin")
    service = FakeOperationsService()
    async with _client(service, tokens, {"admin"}) as client:
        response = await client.get(
            "/api/debug/guard/operations", cookies={"wls": session_id}
        )

    assert response.status_code == 200
    assert service.calls[0]["admin"] is True


async def test_operations_route_forwards_all_filters_and_pagination() -> None:
    sessions = InMemoryWaitingListSessionRepository()
    tokens = WaitingListTokenService(sessions)
    session_id, _ = await tokens.issue(user_id="guardian")
    service = FakeOperationsService()
    async with _client(service, tokens) as client:
        response = await client.get(
            "/api/debug/guard/operations",
            params={
                "child_id": "child-2",
                "chat_id": "chat-2",
                "chat_name": "Class",
                "decision": "yes",
                "date_from": "2026-10-01",
                "date_to": "2026-10-15",
                "limit": "10",
                "cursor": "next-page",
            },
            cookies={"wls": session_id},
        )

    assert response.status_code == 200
    assert service.calls == [
        {
            "session_id": session_id,
            "child_user_id": "child-2",
            "chat_id": "chat-2",
            "chat_name": "Class",
            "decision": "yes",
            "date_from": datetime(2026, 10, 1, tzinfo=timezone.utc),
            "date_to": datetime(2026, 10, 16, tzinfo=timezone.utc),
            "limit": 10,
            "cursor": "next-page",
            "admin": False,
        }
    ]


async def test_operations_token_exchange_sets_session_cookie_for_valid_token() -> None:
    sessions = InMemoryWaitingListSessionRepository()
    tokens = WaitingListTokenService(sessions)
    _, token = await tokens.issue(user_id="guardian")
    service = FakeOperationsService()
    async with _client(service, tokens) as client:
        response = await client.get(
            f"/q/guard/operations/{token}", follow_redirects=False
        )
    assert response.status_code == 303
    assert response.headers["location"] == "/debug/guard/operations"
    assert "wls=" in response.headers["set-cookie"]


async def test_operations_detail_and_context_reject_expired_session() -> None:
    sessions = InMemoryWaitingListSessionRepository()
    tokens = WaitingListTokenService(sessions)
    service = FakeOperationsService()
    async with _client(service, tokens) as client:
        detail = await client.get(
            "/api/debug/guard/operations/assessment-1", cookies={"wls": "expired"}
        )
        context = await client.get(
            "/api/debug/guard/operations/assessment-1/context",
            cookies={"wls": "expired"},
        )
    assert detail.status_code == 401
    assert context.status_code == 401


async def test_admin_route_requires_admin_session_and_returns_snapshot() -> None:
    sessions = InMemoryWaitingListSessionRepository()
    tokens = WaitingListTokenService(sessions)
    session_id, _ = await tokens.issue(user_id="admin")
    service = FakeOperationsService()
    ops = FakeOpsSnapshot()
    async with _client(service, tokens, {"admin"}, ops) as client:
        no_cookie = await client.get("/api/debug/guard/admin")
        response = await client.get(
            "/api/debug/guard/admin",
            params={"period": "1h", "provider": "waha", "worker_id": "w1"},
            cookies={"wls": session_id},
        )

    assert no_cookie.status_code == 401
    assert response.status_code == 200
    body = response.json()
    assert body["period"] == "1h"
    assert body["sections"]["providers"]["available"] is True
    assert body["ai_runtime_config"]["security"]["enabled"] is True
    assert "health" in body
    assert ops.calls == [
        {"period": "1h", "provider": "waha", "worker_id": "w1", "user_id": None}
    ]


async def test_live_analyzer_queue_is_admin_only_and_uncached() -> None:
    sessions = InMemoryWaitingListSessionRepository()
    tokens = WaitingListTokenService(sessions)
    admin, _ = await tokens.issue(user_id="admin")
    guardian, _ = await tokens.issue(user_id="guardian")
    ops = FakeOpsSnapshot()
    async with _client(FakeOperationsService(), tokens, {"admin"}, ops) as client:
        path = "/api/debug/guard/admin/live-analyzer-queue"
        assert (await client.get(path)).status_code == 401
        assert (await client.get(path, cookies={"wls": guardian})).status_code == 401
        response = await client.get(path, cookies={"wls": admin})
        assert response.status_code == 200
        assert response.headers["cache-control"] == "no-store"
        assert response.json()["channels"]["private"]["processing"] == 1
    assert ops.calls == [{"live_analyzer_queue": True}]


async def test_ai_execution_history_is_admin_only_and_bounded() -> None:
    sessions = InMemoryWaitingListSessionRepository()
    tokens = WaitingListTokenService(sessions)
    admin_session, _ = await tokens.issue(user_id="admin")
    ops = FakeOpsSnapshot()
    async with _client(FakeOperationsService(), tokens, {"admin"}, ops) as client:
        denied = await client.get("/api/debug/guard/admin/ai-executions")
        response = await client.get(
            "/api/debug/guard/admin/ai-executions",
            params={"period": "7d", "component": "guard_security", "limit": 20},
            cookies={"wls": admin_session},
        )
        invalid = await client.get(
            "/api/debug/guard/admin/ai-executions?provider=invalid",
            cookies={"wls": admin_session},
        )

    assert denied.status_code == 401
    assert response.status_code == 200
    assert response.json()["items"][0]["component"] == "guard_security"
    assert ops.calls[-1] == {
        "period": "7d",
        "component": "guard_security",
        "provider": None,
        "model": None,
        "status": None,
        "error_type": None,
        "limit": 20,
        "before_created_at": None,
        "before_id": None,
    }
    assert invalid.status_code == 422


async def test_cognitive_judge_evaluations_browser_validates_filters() -> None:
    """The situation-level cognitive evaluations browser: the 3-valued
    decision filters, the per-stage drill and the cognitive exclusion
    set — binary-only filters are rejected for the cognitive
    population."""
    sessions = InMemoryWaitingListSessionRepository()
    tokens = WaitingListTokenService(sessions)
    admin_session, _ = await tokens.issue(user_id="admin")
    judges = FakeGuardJudgesService()
    async with _client(
        FakeOperationsService(),
        tokens,
        {"admin"},
        FakeOpsSnapshot(),
        judges=judges,
    ) as client:
        ok = await client.get(
            "/api/debug/guard/admin/judge-evaluations",
            params={
                "period": "7d",
                "guard_type": "cognitive",
                "analyzer_decision": "alert",
                "judge_decision": "no_alert",
                "stage": "severity",
            },
            cookies={"wls": admin_session},
        )
        bad_binary_filter = await client.get(
            "/api/debug/guard/admin/judge-evaluations",
            params={"guard_type": "cognitive", "verdict": "incorrect"},
            cookies={"wls": admin_session},
        )
        bad_analyzer_decision = await client.get(
            "/api/debug/guard/admin/judge-evaluations",
            params={"guard_type": "cognitive", "analyzer_decision": "true"},
            cookies={"wls": admin_session},
        )
        bad_judge_decision = await client.get(
            "/api/debug/guard/admin/judge-evaluations",
            params={"guard_type": "cognitive", "judge_decision": "true"},
            cookies={"wls": admin_session},
        )
        bad_exclusion = await client.get(
            "/api/debug/guard/admin/judge-evaluations",
            params={"guard_type": "cognitive", "exclusion_reason": "judge_null"},
            cookies={"wls": admin_session},
        )
        bad_stage = await client.get(
            "/api/debug/guard/admin/judge-evaluations",
            params={"guard_type": "cognitive", "stage": "discovery"},
            cookies={"wls": admin_session},
        )
        stage_without_cognitive = await client.get(
            "/api/debug/guard/admin/judge-evaluations",
            params={"stage": "severity"},
            cookies={"wls": admin_session},
        )
        unauthorized = await client.get(
            "/api/debug/guard/admin/judge-evaluations",
            params={"guard_type": "cognitive"},
        )

    assert ok.status_code == 200
    assert ok.json()["items"][0]["situation_key"] == "S1"
    assert judges.calls == [
        {
            "method": "cognitive_evaluations",
            "period": "7d",
            "analyzer_decision": "alert",
            "judge_decision": "no_alert",
            "stage": "severity",
            "exclusion_reason": None,
            "limit": 50,
            "before_created_at": None,
            "before_id": None,
        }
    ]
    assert bad_binary_filter.status_code == 422
    assert bad_analyzer_decision.status_code == 422
    assert bad_judge_decision.status_code == 422
    assert bad_exclusion.status_code == 422
    assert bad_stage.status_code == 422
    assert stage_without_cognitive.status_code == 422
    assert unauthorized.status_code == 401


async def test_judge_evaluation_investigation_and_human_review_are_admin_only() -> None:
    sessions = InMemoryWaitingListSessionRepository()
    tokens = WaitingListTokenService(sessions)
    admin_session, _ = await tokens.issue(user_id="admin")
    guardian_session, _ = await tokens.issue(user_id="guardian")
    judges = FakeGuardJudgesService()
    candidates = FakeRegressionCandidatesService()
    evaluation_id = "00000000-0000-0000-0000-000000000001"
    async with _client(
        FakeOperationsService(),
        tokens,
        {"admin"},
        FakeOpsSnapshot(),
        judges=judges,
        candidates=candidates,
    ) as client:
        denied_list = await client.get(
            "/api/debug/guard/admin/judge-evaluations",
            cookies={"wls": guardian_session},
        )
        listed = await client.get(
            "/api/debug/guard/admin/judge-evaluations",
            params={
                "period": "7d",
                "guard_type": "security",
                "verdict": "incorrect",
                "potential_category": "potential_false_negative",
            },
            cookies={"wls": admin_session},
        )
        denied_detail = await client.get(
            f"/api/debug/guard/admin/judge-evaluations/{evaluation_id}",
            cookies={"wls": guardian_session},
        )
        detail = await client.get(
            f"/api/debug/guard/admin/judge-evaluations/{evaluation_id}",
            cookies={"wls": admin_session},
        )
        review = await client.post(
            f"/api/debug/guard/admin/judge-evaluations/{evaluation_id}/review",
            json={"verdict": "judge_correct"},
            cookies={"wls": admin_session},
        )
        invalid_review = await client.post(
            f"/api/debug/guard/admin/judge-evaluations/{evaluation_id}/review",
            json={"verdict": "proven_correct"},
            cookies={"wls": admin_session},
        )
        both_incorrect_without_ground_truth = await client.post(
            f"/api/debug/guard/admin/judge-evaluations/{evaluation_id}/review",
            json={"verdict": "both_incorrect"},
            cookies={"wls": admin_session},
        )
        both_incorrect_with_ground_truth = await client.post(
            f"/api/debug/guard/admin/judge-evaluations/{evaluation_id}/review",
            json={
                "verdict": "both_incorrect",
                "ground_truth": {"decision": True, "child_role": "target"},
            },
            cookies={"wls": admin_session},
        )
        # A cognitive review carries the three-valued situation decision
        # plus the human-confirmed stage corrections — validated against
        # the pinned runtime contracts (a malformed stage is a 422).
        judges.payload["guard_type"] = "cognitive"
        cognitive_review = await client.post(
            f"/api/debug/guard/admin/judge-evaluations/{evaluation_id}/review",
            json={
                "verdict": "both_incorrect",
                "ground_truth": {
                    "decision": "no_alert",
                    "stage_corrections": [
                        {
                            "stage": "severity",
                            "harm_id": "H1",
                            "expected": {"harm_severity": "low"},
                        }
                    ],
                },
            },
            cookies={"wls": admin_session},
        )
        invalid_stage_review = await client.post(
            f"/api/debug/guard/admin/judge-evaluations/{evaluation_id}/review",
            json={
                "verdict": "both_incorrect",
                "ground_truth": {
                    "decision": "no_alert",
                    "stage_corrections": [
                        {
                            "stage": "severity",
                            "expected": {"harm_severity": "low"},
                        }
                    ],
                },
            },
            cookies={"wls": admin_session},
        )
        denied_candidates = await client.get(
            "/api/debug/guard/admin/regression-candidates",
            cookies={"wls": guardian_session},
        )
        judges.payload["deleted"] = True
        deleted = await client.get(
            f"/api/debug/guard/admin/judge-evaluations/{evaluation_id}",
            cookies={"wls": admin_session},
        )

    assert denied_list.status_code == 401
    assert listed.status_code == 200
    assert "serialized_input" not in listed.json()["items"][0]
    assert "analyzer_output" not in listed.json()["items"][0]
    assert denied_detail.status_code == 401
    assert detail.status_code == 200
    assert detail.json()["serialized_input"] == (
        '{"messages":[{"id":"m1","text":"private"}]}'
    )
    assert review.status_code == 200
    assert review.json()["human_verdict"] == "judge_correct"
    # The submission outcome includes the synchronous candidate state.
    assert review.json()["candidate"]["status"] == "awaiting_approval"
    assert review.json()["candidate"]["human_ground_truth"]["decision"] is True
    assert invalid_review.status_code == 422
    assert both_incorrect_without_ground_truth.status_code == 422
    assert both_incorrect_with_ground_truth.status_code == 200
    assert (
        both_incorrect_with_ground_truth.json()["candidate"]["human_ground_truth"][
            "decision"
        ]
        is True
    )
    # The cognitive submission reaches the review service with the
    # stage corrections intact (the payload shape the review event and
    # the candidate derivation read).
    assert cognitive_review.status_code == 200
    cognitive_call = next(
        call
        for call in judges.calls
        if call.get("method") == "record_human_review"
        and call.get("human_verdict") == "both_incorrect"
        and call.get("ground_truth", {}).get("decision") == "no_alert"
    )
    assert cognitive_call["ground_truth"]["stage_corrections"] == [
        {
            "stage": "severity",
            "harm_id": "H1",
            "expected": {"harm_severity": "low"},
        }
    ]
    # A per-harm stage correction without the harm id is rejected.
    assert invalid_stage_review.status_code == 422
    assert any(
        call.get("ground_truth")
        == {
            "decision": True,
            "category": None,
            "child_role": "target",
            "stage_corrections": None,
        }
        for call in judges.calls
        if call.get("method") == "record_human_review"
    )
    assert denied_candidates.status_code == 401
    assert deleted.status_code == 404
    assert any(
        call.get("reviewer_user_id") == "admin"
        for call in judges.calls
        if call.get("method") == "evaluation_detail"
    )


async def test_guard_judges_route_is_admin_only_and_forwards_filters() -> None:
    sessions = InMemoryWaitingListSessionRepository()
    tokens = WaitingListTokenService(sessions)
    admin_session, _ = await tokens.issue(user_id="admin")
    guardian_session, _ = await tokens.issue(user_id="guardian")
    judges = FakeGuardJudgesService()
    async with _client(
        FakeOperationsService(), tokens, {"admin"}, FakeOpsSnapshot(), judges=judges
    ) as client:
        denied = await client.get(
            "/api/debug/guard/admin/judges", cookies={"wls": guardian_session}
        )
        response = await client.get(
            "/api/debug/guard/admin/judges",
            params={
                "period": "7d",
                "guard_type": "security",
                "verdict": "incorrect",
                "failure_category": "potential_false_negative",
            },
            cookies={"wls": admin_session},
        )
        invalid = await client.get(
            "/api/debug/guard/admin/judges?period=15m",
            cookies={"wls": admin_session},
        )

    assert denied.status_code == 401
    assert response.status_code == 200
    config = response.json()["guards"]["security"]["config"]
    assert config["enabled"] is False
    assert config["sampling_rate"] == 0.25
    assert config["model"] == "gpt-5.4"
    assert config["timeout_seconds"] == 60
    assert config["max_retries"] == 1
    assert config["job_max_attempts"] == 2
    assert config["langsmith_max_attempts"] == 3
    assert config["snapshot_retention_days"] == 30
    assert response.json()["disagreements"] == []
    assert judges.calls == [
        {
            "period": "7d",
            "guard_type": "security",
            "verdict": "incorrect",
            "failure_category": "potential_false_negative",
        }
    ]
    assert invalid.status_code == 422


async def test_judge_agreement_and_cell_routes_forward_filters_and_preserve_null() -> (
    None
):
    sessions = InMemoryWaitingListSessionRepository()
    tokens = WaitingListTokenService(sessions)
    admin_session, _ = await tokens.issue(user_id="admin")
    judges = FakeGuardJudgesService()
    async with _client(
        FakeOperationsService(), tokens, {"admin"}, FakeOpsSnapshot(), judges=judges
    ) as client:
        agreement = await client.get(
            "/api/debug/guard/admin/judge-agreement",
            params={
                "period": "7d",
                "guard_type": "exposure",
                "verdict": "incorrect",
                "failure_category": "evidence_incomplete",
            },
            cookies={"wls": admin_session},
        )
        cell = await client.get(
            "/api/debug/guard/admin/judge-evaluations",
            params={
                "period": "7d",
                "guard_type": "security",
                "analyzer_decision": "null",
                "judge_decision": "false",
            },
            cookies={"wls": admin_session},
        )
        exclusion = await client.get(
            "/api/debug/guard/admin/judge-evaluations",
            params={
                "period": "7d",
                "guard_type": "security",
                "exclusion_reason": "judge_null_correction",
                "analyzer_decision": "true",
            },
            cookies={"wls": admin_session},
        )
        invalid = await client.get(
            "/api/debug/guard/admin/judge-evaluations?analyzer_decision=unknown",
            cookies={"wls": admin_session},
        )

    assert agreement.status_code == 200
    assert agreement.json()["matrices"]["security"]["total"] == 1
    assert (
        agreement.json()["matrices"]["exposure"]["population_basis"]
        == "latest_judge_evaluation_per_assessment"
    )
    assert cell.status_code == 200
    assert exclusion.status_code == 200
    assert judges.calls[-3] == {
        "method": "agreement_matrix",
        "period": "7d",
        "guard_type": "exposure",
        "verdict": "incorrect",
        "failure_category": "evidence_incomplete",
        "analyzer_mode": None,
    }
    assert judges.calls[-2]["analyzer_decision"] == "null"
    assert judges.calls[-2]["judge_decision"] == "false"
    assert judges.calls[-1] == {
        "method": "evaluations",
        "period": "7d",
        "guard_type": "security",
        "verdict": None,
        "failure_category": None,
        "analyzer_mode": None,
        "potential_category": None,
        "analyzer_decision": "true",
        "judge_decision": None,
        "exclusion_reason": "judge_null_correction",
        "limit": 50,
        "before_created_at": None,
        "before_id": None,
    }
    assert invalid.status_code == 422


async def test_guard_judges_route_reports_missing_reporting_service() -> None:
    sessions = InMemoryWaitingListSessionRepository()
    tokens = WaitingListTokenService(sessions)
    admin_session, _ = await tokens.issue(user_id="admin")
    async with _client(
        FakeOperationsService(), tokens, {"admin"}, FakeOpsSnapshot()
    ) as client:
        response = await client.get(
            "/api/debug/guard/admin/judges", cookies={"wls": admin_session}
        )
    assert response.status_code == 503


async def test_review_sample_routes_require_admin_and_forward_filters() -> None:
    sessions = InMemoryWaitingListSessionRepository()
    tokens = WaitingListTokenService(sessions)
    admin_session, _ = await tokens.issue(user_id="admin")
    guardian_session, _ = await tokens.issue(user_id="guardian")
    sampling = FakeReviewSamplingService()
    async with _client(
        FakeOperationsService(),
        tokens,
        {"admin"},
        FakeOpsSnapshot(),
        review_sampling=sampling,
    ) as client:
        denied = await client.get(
            "/api/debug/guard/admin/review-samples",
            cookies={"wls": guardian_session},
        )
        response = await client.get(
            "/api/debug/guard/admin/review-samples",
            params={"status": "selected", "guard_type": "security", "limit": 25},
            cookies={"wls": admin_session},
        )
        invalid = await client.get(
            "/api/debug/guard/admin/review-samples?status=unknown",
            cookies={"wls": admin_session},
        )

    assert denied.status_code == 401
    assert response.status_code == 200
    payload = response.json()
    # Blind queue: pending items expose no analyzer/judge decisions.
    assert payload["items"][0]["status"] == "selected"
    assert "analyzer_decision" not in payload["items"][0]
    assert payload["stats"]["selected_total"] == 1
    assert sampling.queue_calls == [
        {
            "status": "selected",
            "guard_type": "security",
            "limit": 25,
            "before_created_at": None,
            "before_id": None,
        }
    ]
    assert invalid.status_code == 422


async def test_glide_review_queue_matches_period_and_current_newsletter() -> None:
    sessions = InMemoryWaitingListSessionRepository()
    tokens = WaitingListTokenService(sessions)
    admin_session, _ = await tokens.issue(user_id="admin")
    sampling = FakeReviewSamplingService()
    async with _client(
        FakeOperationsService(),
        tokens,
        {"admin"},
        FakeOpsSnapshot(),
        review_sampling=sampling,
    ) as client:
        cookies = {"wls": admin_session}
        page = await client.get("/debug/guard/quality")
        assert page.status_code == 200
        assert "Review next sample" in page.text
        assert "guardReviewRenderDetail" in page.text
        response = await client.get(
            "/api/debug/guard/admin/review-samples",
            params={
                "status": "selected",
                "guard_type": "newsletter",
                "period": "7d",
                "analyzer_prompt_version": "current",
            },
            cookies=cookies,
        )
        assert response.status_code == 200
        request = sampling.queue_calls[-1]
        assert str(request["analyzer_prompt_version"]).startswith("newsletter-v2")
        assert isinstance(request["since"], datetime)
        invalid = await client.get(
            "/api/debug/guard/admin/review-samples?period=bogus",
            cookies=cookies,
        )
        assert invalid.status_code == 422


async def test_review_sample_detail_and_label_routes() -> None:
    sessions = InMemoryWaitingListSessionRepository()
    tokens = WaitingListTokenService(sessions)
    admin_session, _ = await tokens.issue(user_id="admin")
    sampling = FakeReviewSamplingService()
    sample_id = "11111111-1111-1111-1111-111111111111"
    async with _client(
        FakeOperationsService(),
        tokens,
        {"admin"},
        FakeOpsSnapshot(),
        review_sampling=sampling,
    ) as client:
        detail = await client.get(
            f"/api/debug/guard/admin/review-samples/{sample_id}",
            cookies={"wls": admin_session},
        )
        labeled = await client.post(
            f"/api/debug/guard/admin/review-samples/{sample_id}/label",
            json={"label": "true"},
            cookies={"wls": admin_session},
        )
        invalid_label = await client.post(
            f"/api/debug/guard/admin/review-samples/{sample_id}/label",
            json={"label": "maybe"},
            cookies={"wls": admin_session},
        )
        missing = await client.get(
            "/api/debug/guard/admin/review-samples/"
            "99999999-9999-9999-9999-999999999999",
            cookies={"wls": admin_session},
        )

    assert detail.status_code == 200
    blind = detail.json()
    assert blind["serialized_input"]
    # Blind detail never carries analyzer/judge decisions or models.
    for forbidden in ("analyzer_decision", "judge_decision", "analyzer_model"):
        assert forbidden not in blind
    assert labeled.status_code == 200
    reveal = labeled.json()
    assert reveal["status"] == "reviewed"
    assert reveal["analyzer_decision"] == "true"
    assert reveal["judge_decision"] == "true"
    assert invalid_label.status_code == 422
    assert missing.status_code == 404


async def test_review_sample_routes_report_missing_service() -> None:
    sessions = InMemoryWaitingListSessionRepository()
    tokens = WaitingListTokenService(sessions)
    admin_session, _ = await tokens.issue(user_id="admin")
    async with _client(
        FakeOperationsService(), tokens, {"admin"}, FakeOpsSnapshot()
    ) as client:
        response = await client.get(
            "/api/debug/guard/admin/review-samples", cookies={"wls": admin_session}
        )
    assert response.status_code == 503


async def test_admin_route_rejects_non_admin_and_missing_service() -> None:
    sessions = InMemoryWaitingListSessionRepository()
    tokens = WaitingListTokenService(sessions)
    session_id, _ = await tokens.issue(user_id="guardian")
    service = FakeOperationsService()
    async with _client(service, tokens, {"admin"}, FakeOpsSnapshot()) as client:
        response = await client.get(
            "/api/debug/guard/admin", cookies={"wls": session_id}
        )
    async with _client(service, tokens, {"admin"}) as client:
        missing = await client.get(
            "/api/debug/guard/admin", cookies={"wls": session_id}
        )

    assert response.status_code == 401
    assert missing.status_code == 401


async def test_admin_user_detail_and_errors_require_admin() -> None:
    sessions = InMemoryWaitingListSessionRepository()
    tokens = WaitingListTokenService(sessions)
    session_id, _ = await tokens.issue(user_id="admin")
    guardian_session, _ = await tokens.issue(user_id="guardian")
    service = FakeOperationsService()
    ops = FakeOpsSnapshot()
    errors = FakeErrorView()
    async with _client(service, tokens, {"admin"}, ops, errors) as client:
        detail = await client.get(
            "/api/debug/guard/admin/users/1234",
            cookies={"wls": session_id},
        )
        error_list = await client.get(
            "/api/debug/guard/admin/errors",
            params={"subsystem": "waha_message_consumer", "severity": "retryable"},
            cookies={"wls": session_id},
        )
    async with _client(
        service, tokens, {"admin"}, FakeOpsSnapshot(), FakeErrorView()
    ) as client:
        non_admin = await client.get(
            "/api/debug/guard/admin/users/1234", cookies={"wls": guardian_session}
        )
        no_service = _client(service, tokens, {"admin"})
        missing = await no_service.get(
            "/api/debug/guard/admin/errors", cookies={"wls": session_id}
        )

    assert detail.status_code == 200
    assert detail.json()["user"]["first_name"] == "Shay"
    assert error_list.status_code == 200
    assert error_list.json()["errors"][0]["subsystem"] == "waha_message_consumer"
    assert error_list.json()["aggregates"][0]["count"] == 1
    assert non_admin.status_code == 401
    assert missing.status_code == 401


async def test_operations_token_exchange_rejects_expired_token() -> None:
    sessions = InMemoryWaitingListSessionRepository()
    tokens = WaitingListTokenService(sessions)
    _, _ = await tokens.issue(user_id="guardian")
    service = FakeOperationsService()
    async with _client(service, tokens) as client:
        response = await client.get("/q/guard/operations/not-a-token")

    assert response.status_code == 200
    assert "expired" in response.text


def test_admin_page_has_no_sensitive_fields() -> None:
    lowered = ADMIN_DASHBOARD_PAGE.lower()
    for forbidden in (
        "management_token",
        "qr_image",
        "api_key",
        "webhook_token",
        "credentials",
        "last_qr_image",
    ):
        assert forbidden not in lowered


class _MissingDataService(FakeOperationsService):
    """Telemetry service where activity and analysis lookups find nothing."""

    async def list_activity(self, **kwargs):
        return None

    async def get_analysis(self, **kwargs):
        return None

    async def get_context(self, **kwargs):
        return None


async def test_admin_snapshot_omits_health_when_rules_not_configured() -> None:
    sessions = InMemoryWaitingListSessionRepository()
    tokens = WaitingListTokenService(sessions)
    admin_session, _ = await tokens.issue(user_id="admin")
    app = FastAPI()
    app.include_router(
        build_guard_operations_router(
            service=FakeOperationsService(),
            token_service=tokens,
            admin_user_ids={"admin"},
            ops_center_service=FakeOpsSnapshot(),
            ops_health_rules=None,
        )
    )
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="https://test"
    ) as client:
        response = await client.get(
            "/api/debug/guard/admin", cookies={"wls": admin_session}
        )

    assert response.status_code == 200
    assert "health" not in response.json()


async def test_judge_evaluation_routes_report_missing_judges_service() -> None:
    sessions = InMemoryWaitingListSessionRepository()
    tokens = WaitingListTokenService(sessions)
    admin_session, _ = await tokens.issue(user_id="admin")
    evaluation_id = "00000000-0000-0000-0000-000000000001"
    async with _client(
        FakeOperationsService(), tokens, {"admin"}, FakeOpsSnapshot()
    ) as client:
        evaluations = await client.get(
            "/api/debug/guard/admin/judge-evaluations", cookies={"wls": admin_session}
        )
        detail = await client.get(
            f"/api/debug/guard/admin/judge-evaluations/{evaluation_id}",
            cookies={"wls": admin_session},
        )
        review = await client.post(
            f"/api/debug/guard/admin/judge-evaluations/{evaluation_id}/review",
            json={"verdict": "judge_correct"},
            cookies={"wls": admin_session},
        )

    assert evaluations.status_code == 503
    assert detail.status_code == 503
    assert review.status_code == 503


async def test_admin_errors_report_missing_error_view() -> None:
    sessions = InMemoryWaitingListSessionRepository()
    tokens = WaitingListTokenService(sessions)
    admin_session, _ = await tokens.issue(user_id="admin")
    async with _client(
        FakeOperationsService(), tokens, {"admin"}, FakeOpsSnapshot()
    ) as client:
        response = await client.get(
            "/api/debug/guard/admin/errors", cookies={"wls": admin_session}
        )

    assert response.status_code == 503


async def test_judge_routes_reject_invalid_filters() -> None:
    sessions = InMemoryWaitingListSessionRepository()
    tokens = WaitingListTokenService(sessions)
    admin_session, _ = await tokens.issue(user_id="admin")
    judges = FakeGuardJudgesService()
    async with _client(
        FakeOperationsService(), tokens, {"admin"}, FakeOpsSnapshot(), judges=judges
    ) as client:
        bad_judges_guard_type = await client.get(
            "/api/debug/guard/admin/judges?guard_type=weird",
            cookies={"wls": admin_session},
        )
        bad_judges_verdict = await client.get(
            "/api/debug/guard/admin/judges?verdict=weird",
            cookies={"wls": admin_session},
        )
        bad_period = await client.get(
            "/api/debug/guard/admin/judge-evaluations?period=15m",
            cookies={"wls": admin_session},
        )
        bad_guard_type = await client.get(
            "/api/debug/guard/admin/judge-evaluations?guard_type=weird",
            cookies={"wls": admin_session},
        )
        bad_verdict = await client.get(
            "/api/debug/guard/admin/judge-evaluations?verdict=weird",
            cookies={"wls": admin_session},
        )
        bad_category = await client.get(
            "/api/debug/guard/admin/judge-evaluations?potential_category=weird",
            cookies={"wls": admin_session},
        )
        bad_exclusion_reason = await client.get(
            "/api/debug/guard/admin/judge-evaluations?exclusion_reason=weird",
            cookies={"wls": admin_session},
        )
        bad_cursor = await client.get(
            "/api/debug/guard/admin/judge-evaluations"
            "?before_created_at=2026-11-01T00:00:00Z",
            cookies={"wls": admin_session},
        )

    assert bad_judges_guard_type.status_code == 422
    assert bad_judges_verdict.status_code == 422
    assert bad_period.status_code == 422
    assert bad_guard_type.status_code == 422
    assert bad_verdict.status_code == 422
    assert bad_category.status_code == 422
    assert bad_exclusion_reason.status_code == 422
    assert bad_cursor.status_code == 422
    assert judges.calls == []


async def test_judge_human_review_returns_404_for_expired_evaluation() -> None:
    sessions = InMemoryWaitingListSessionRepository()
    tokens = WaitingListTokenService(sessions)
    admin_session, _ = await tokens.issue(user_id="admin")
    judges = FakeGuardJudgesService()
    judges.payload["deleted"] = True
    evaluation_id = "00000000-0000-0000-0000-000000000001"
    async with _client(
        FakeOperationsService(), tokens, {"admin"}, FakeOpsSnapshot(), judges=judges
    ) as client:
        response = await client.post(
            f"/api/debug/guard/admin/judge-evaluations/{evaluation_id}/review",
            json={"verdict": "judge_correct"},
            cookies={"wls": admin_session},
        )

    assert response.status_code == 404
    assert response.json()["detail"] == (
        "evaluation snapshot unavailable (expired or deleted)"
    )


async def test_regression_candidate_endpoints_are_admin_only_and_validate() -> None:
    sessions = InMemoryWaitingListSessionRepository()
    tokens = WaitingListTokenService(sessions)
    admin_session, _ = await tokens.issue(user_id="admin")
    guardian_session, _ = await tokens.issue(user_id="guardian")
    candidates = FakeRegressionCandidatesService()
    evaluation_id = "00000000-0000-0000-0000-000000000001"
    async with _client(
        FakeOperationsService(),
        tokens,
        {"admin"},
        FakeOpsSnapshot(),
        candidates=candidates,
    ) as client:
        denied_list = await client.get(
            "/api/debug/guard/admin/regression-candidates",
            cookies={"wls": guardian_session},
        )
        listed = await client.get(
            "/api/debug/guard/admin/regression-candidates",
            params={"guard_type": "security", "status": "awaiting_approval"},
            cookies={"wls": admin_session},
        )
        invalid_guard = await client.get(
            "/api/debug/guard/admin/regression-candidates",
            params={"guard_type": "bogus"},
            cookies={"wls": admin_session},
        )
        invalid_status = await client.get(
            "/api/debug/guard/admin/regression-candidates",
            params={"status": "bogus"},
            cookies={"wls": admin_session},
        )
        bad_cursor = await client.get(
            "/api/debug/guard/admin/regression-candidates"
            "?before_reviewed_at=2026-12-01T00:00:00Z",
            cookies={"wls": admin_session},
        )
        denied_detail = await client.get(
            f"/api/debug/guard/admin/regression-candidates/{evaluation_id}",
            cookies={"wls": guardian_session},
        )
        detail = await client.get(
            f"/api/debug/guard/admin/regression-candidates/{evaluation_id}",
            cookies={"wls": admin_session},
        )
        denied_decision = await client.post(
            f"/api/debug/guard/admin/regression-candidates/{evaluation_id}/decision",
            json={"decision": "approved"},
            cookies={"wls": guardian_session},
        )
        decision = await client.post(
            f"/api/debug/guard/admin/regression-candidates/{evaluation_id}/decision",
            json={"decision": "approved", "note": "verified"},
            cookies={"wls": admin_session},
        )
        candidates.decisions_enabled = False
        disabled_decision = await client.post(
            f"/api/debug/guard/admin/regression-candidates/{evaluation_id}/decision",
            json={"decision": "approved"},
            cookies={"wls": admin_session},
        )
        disabled_listing = await client.get(
            "/api/debug/guard/admin/regression-candidates",
            cookies={"wls": admin_session},
        )
        candidates.decisions_enabled = True
        invalid_decision = await client.post(
            f"/api/debug/guard/admin/regression-candidates/{evaluation_id}/decision",
            json={"decision": "maybe"},
            cookies={"wls": admin_session},
        )
        candidates.payload["decide_error"] = True
        rejected_decision = await client.post(
            f"/api/debug/guard/admin/regression-candidates/{evaluation_id}/decision",
            json={"decision": "approved"},
            cookies={"wls": admin_session},
        )
        candidates.payload["decide_error"] = False
        candidates.payload["missing"] = True
        missing_decision = await client.post(
            f"/api/debug/guard/admin/regression-candidates/{evaluation_id}/decision",
            json={"decision": "approved"},
            cookies={"wls": admin_session},
        )
        missing_detail = await client.get(
            f"/api/debug/guard/admin/regression-candidates/{evaluation_id}",
            cookies={"wls": admin_session},
        )

    assert denied_list.status_code == 401
    assert listed.status_code == 200
    assert listed.json()["summary"]["awaiting_approval"] == 1
    assert listed.json()["gold_source"]["available"] is True
    assert listed.json()["items"][0]["status"] == "awaiting_approval"
    assert listed.json()["next_cursor"] is None
    assert invalid_guard.status_code == 422
    assert invalid_status.status_code == 422
    assert bad_cursor.status_code == 422
    assert denied_detail.status_code == 401
    assert detail.status_code == 200
    assert detail.json()["proposed_case"]["case_id"] == "investigation_abc"
    assert denied_decision.status_code == 401
    assert decision.status_code == 200
    assert decision.json()["status"] == "approved"
    # Privacy gate: decisions disabled pending retention approval → 503,
    # and the listing reports decisions_enabled so the UI hides actions.
    assert disabled_decision.status_code == 503
    assert "retention approval" in disabled_decision.json()["detail"]
    assert disabled_listing.json()["decisions_enabled"] is False
    assert invalid_decision.status_code == 422
    assert rejected_decision.status_code == 422
    assert "without ground truth" in rejected_decision.json()["detail"]
    assert missing_decision.status_code == 404
    assert missing_detail.status_code == 404


async def test_regression_candidates_unavailable_without_service() -> None:
    sessions = InMemoryWaitingListSessionRepository()
    tokens = WaitingListTokenService(sessions)
    admin_session, _ = await tokens.issue(user_id="admin")
    async with _client(
        FakeOperationsService(), tokens, {"admin"}, FakeOpsSnapshot()
    ) as client:
        response = await client.get(
            "/api/debug/guard/admin/regression-candidates",
            cookies={"wls": admin_session},
        )

    assert response.status_code == 503


async def test_review_response_survives_without_candidates_service() -> None:
    sessions = InMemoryWaitingListSessionRepository()
    tokens = WaitingListTokenService(sessions)
    admin_session, _ = await tokens.issue(user_id="admin")
    judges = FakeGuardJudgesService()
    evaluation_id = "00000000-0000-0000-0000-000000000001"
    async with _client(
        FakeOperationsService(), tokens, {"admin"}, FakeOpsSnapshot(), judges=judges
    ) as client:
        response = await client.post(
            f"/api/debug/guard/admin/judge-evaluations/{evaluation_id}/review",
            json={"verdict": "judge_correct"},
            cookies={"wls": admin_session},
        )

    assert response.status_code == 200
    assert response.json()["candidate"] is None


async def test_ai_execution_history_rejects_invalid_period_status_and_cursor() -> None:
    sessions = InMemoryWaitingListSessionRepository()
    tokens = WaitingListTokenService(sessions)
    admin_session, _ = await tokens.issue(user_id="admin")
    ops = FakeOpsSnapshot()
    async with _client(FakeOperationsService(), tokens, {"admin"}, ops) as client:
        bad_period = await client.get(
            "/api/debug/guard/admin/ai-executions?period=bogus",
            cookies={"wls": admin_session},
        )
        bad_status = await client.get(
            "/api/debug/guard/admin/ai-executions?status=weird",
            cookies={"wls": admin_session},
        )
        bad_cursor = await client.get(
            "/api/debug/guard/admin/ai-executions"
            "?before_created_at=2026-11-01T00:00:00Z",
            cookies={"wls": admin_session},
        )

    assert bad_period.status_code == 422
    assert bad_status.status_code == 422
    assert bad_cursor.status_code == 422
    assert ops.calls == []


async def test_operations_routes_reject_unknown_session_and_missing_analysis() -> None:
    sessions = InMemoryWaitingListSessionRepository()
    tokens = WaitingListTokenService(sessions)
    session_id, _ = await tokens.issue(user_id="guardian")
    service = _MissingDataService()
    async with _client(service, tokens) as client:
        expired_session = await client.get(
            "/api/debug/guard/operations", cookies={"wls": "expired"}
        )
        expired_list = await client.get(
            "/api/debug/guard/operations", cookies={"wls": session_id}
        )
        context_without_cookie = await client.get(
            "/api/debug/guard/operations/assessment-1/context"
        )
        detail_without_cookie = await client.get(
            "/api/debug/guard/operations/assessment-1"
        )
        missing_context = await client.get(
            "/api/debug/guard/operations/assessment-1/context",
            cookies={"wls": session_id},
        )
        missing_detail = await client.get(
            "/api/debug/guard/operations/assessment-1",
            cookies={"wls": session_id},
        )

    assert expired_session.status_code == 401
    assert expired_session.json()["detail"] == "session expired"
    assert expired_list.status_code == 401
    assert expired_list.json()["detail"] == "session expired"
    assert context_without_cookie.status_code == 401
    assert context_without_cookie.json()["detail"] == "no session"
    assert detail_without_cookie.status_code == 401
    assert detail_without_cookie.json()["detail"] == "no session"
    assert missing_context.status_code == 404
    assert missing_context.json()["detail"] == "analysis not found"
    assert missing_detail.status_code == 404
    assert missing_detail.json()["detail"] == "analysis not found"


async def test_operations_route_forwards_analyzer_filter() -> None:
    sessions = InMemoryWaitingListSessionRepository()
    tokens = WaitingListTokenService(sessions)
    session_id, _ = await tokens.issue(user_id="guardian")
    service = FakeOperationsService()
    async with _client(service, tokens) as client:
        response = await client.get(
            "/api/debug/guard/operations",
            params={"analyzer": "security"},
            cookies={"wls": session_id},
        )

    assert response.status_code == 200
    assert service.calls[0]["analyzer"] == "security"


async def test_review_label_passes_auxiliary_labels() -> None:
    """The blind-label route forwards the optional auxiliary labels to the
    sampling service (validated there against the analyzer contracts)."""
    sessions = InMemoryWaitingListSessionRepository()
    tokens = WaitingListTokenService(sessions)
    session_id, _ = await tokens.issue(user_id="admin")
    sampling = FakeReviewSamplingService()
    service = FakeOperationsService()
    async with _client(
        service,
        tokens,
        admin_user_ids={"admin"},
        ops_snapshot=FakeOpsSnapshot(),
        review_sampling=sampling,
    ) as client:
        response = await client.post(
            "/api/debug/guard/admin/review-samples/11111111-1111-1111-1111-111111111111/label",
            json={"label": "true", "category": "bullying", "child_role": "target"},
            cookies={"wls": session_id},
        )

    assert response.status_code == 200
    assert sampling.label_calls[-1]["category"] == "bullying"
    assert sampling.label_calls[-1]["child_role"] == "target"


async def test_judge_agreement_route_validation_guards() -> None:
    sessions = InMemoryWaitingListSessionRepository()
    tokens = WaitingListTokenService(sessions)
    admin_session, _ = await tokens.issue(user_id="admin")
    judges = FakeGuardJudgesService()
    async with _client(
        FakeOperationsService(),
        tokens,
        {"admin"},
        FakeOpsSnapshot(),
        judges=judges,
    ) as client:
        ok = await client.get(
            "/api/debug/guard/admin/judge-agreement",
            cookies={"wls": admin_session},
        )
        bad_period = await client.get(
            "/api/debug/guard/admin/judge-agreement",
            params={"period": "last-year"},
            cookies={"wls": admin_session},
        )
        bad_guard = await client.get(
            "/api/debug/guard/admin/judge-agreement",
            params={"guard_type": "cognitive"},
            cookies={"wls": admin_session},
        )
        bad_verdict = await client.get(
            "/api/debug/guard/admin/judge-agreement",
            params={"verdict": "proven"},
            cookies={"wls": admin_session},
        )
        bad_mode = await client.get(
            "/api/debug/guard/admin/judge-agreement",
            params={"analyzer_mode": "cognitive"},
            cookies={"wls": admin_session},
        )
        cognitive_ok = await client.get(
            "/api/debug/guard/admin/cognitive-judge-agreement",
            cookies={"wls": admin_session},
        )
        cognitive_bad_period = await client.get(
            "/api/debug/guard/admin/cognitive-judge-agreement",
            params={"period": "last-year"},
            cookies={"wls": admin_session},
        )
        unauthorized = await client.get(
            "/api/debug/guard/admin/cognitive-judge-agreement"
        )
    async with _client(
        FakeOperationsService(), tokens, {"admin"}, FakeOpsSnapshot()
    ) as client:
        unwired = await client.get(
            "/api/debug/guard/admin/judge-agreement",
            cookies={"wls": admin_session},
        )
        cognitive_unwired = await client.get(
            "/api/debug/guard/admin/cognitive-judge-agreement",
            cookies={"wls": admin_session},
        )

    assert ok.status_code == 200
    assert bad_period.status_code == 422
    assert bad_guard.status_code == 422
    assert bad_verdict.status_code == 422
    assert bad_mode.status_code == 422
    assert cognitive_ok.status_code == 200
    assert cognitive_bad_period.status_code == 422
    assert unauthorized.status_code == 401
    assert unwired.status_code == 503
    assert cognitive_unwired.status_code == 503


async def test_review_sample_and_judge_route_guards() -> None:
    """The remaining review-samples and judge route guards: invalid
    cursors/statuses, unwired services (503), missing samples (404) and
    binary judge filter validation."""
    sessions = InMemoryWaitingListSessionRepository()
    tokens = WaitingListTokenService(sessions)
    admin_session, _ = await tokens.issue(user_id="admin")
    sampling = FakeReviewSamplingService()
    judges = FakeGuardJudgesService()
    candidates = FakeRegressionCandidatesService()
    async with _client(
        FakeOperationsService(),
        tokens,
        {"admin"},
        FakeOpsSnapshot(),
        judges=judges,
        review_sampling=sampling,
        candidates=candidates,
    ) as client:
        bad_status = await client.get(
            "/api/debug/guard/admin/review-samples",
            params={"status": "maybe"},
            cookies={"wls": admin_session},
        )
        bad_guard = await client.get(
            "/api/debug/guard/admin/review-samples",
            params={"guard_type": "invalid"},
            cookies={"wls": admin_session},
        )
        bad_cursor = await client.get(
            "/api/debug/guard/admin/review-samples",
            params={"before_created_at": "2026-12-14T00:00:00+00:00"},
            cookies={"wls": admin_session},
        )
        missing = await client.get(
            "/api/debug/guard/admin/review-samples/22222222-2222-2222-2222-222222222222",
            cookies={"wls": admin_session},
        )
        label_missing = await client.post(
            "/api/debug/guard/admin/review-samples/"
            "22222222-2222-2222-2222-222222222222/label",
            json={"label": "true"},
            cookies={"wls": admin_session},
        )
        bad_binary_mode = await client.get(
            "/api/debug/guard/admin/judge-evaluations",
            params={"analyzer_mode": "cognitive"},
            cookies={"wls": admin_session},
        )
        bad_binary_decision = await client.get(
            "/api/debug/guard/admin/judge-evaluations",
            params={"judge_decision": "maybe"},
            cookies={"wls": admin_session},
        )
        unauthorized = await client.get(
            "/api/debug/guard/admin/review-samples",
        )
    async with _client(
        FakeOperationsService(), tokens, {"admin"}, FakeOpsSnapshot()
    ) as client:
        unwired_queue = await client.get(
            "/api/debug/guard/admin/review-samples",
            cookies={"wls": admin_session},
        )
        unwired_detail = await client.get(
            "/api/debug/guard/admin/review-samples/11111111-1111-1111-1111-111111111111",
            cookies={"wls": admin_session},
        )
        unwired_label = await client.post(
            "/api/debug/guard/admin/review-samples/"
            "11111111-1111-1111-1111-111111111111/label",
            json={"label": "true"},
            cookies={"wls": admin_session},
        )
        unwired_quality = await client.get(
            "/api/debug/guard/admin/quality-estimates",
            cookies={"wls": admin_session},
        )
        unwired_judges_snapshot = await client.get(
            "/api/debug/guard/admin/judges",
            cookies={"wls": admin_session},
        )

    assert bad_status.status_code == 422
    assert bad_guard.status_code == 422
    assert bad_cursor.status_code == 422
    assert missing.status_code == 404
    assert label_missing.status_code == 404
    assert bad_binary_mode.status_code == 422
    assert bad_binary_decision.status_code == 422
    assert unauthorized.status_code == 401
    assert unwired_queue.status_code == 503
    assert unwired_detail.status_code == 503
    assert unwired_label.status_code == 503
    assert unwired_quality.status_code == 503
    assert unwired_judges_snapshot.status_code == 503


async def test_glide_quality_route_separate_cohorts_and_auth() -> None:
    class GlideQuality:
        async def glide_estimates(self, **kwargs):
            return kwargs

    sessions = InMemoryWaitingListSessionRepository()
    tokens = WaitingListTokenService(sessions)
    session_id, _ = await tokens.issue(user_id="admin")
    async with _client(
        FakeOperationsService(),
        tokens,
        admin_user_ids={"admin"},
        ops_snapshot=FakeOpsSnapshot(),
        estimation=GlideQuality(),
    ) as client:
        page = await client.get("/debug/guard/quality")
        assert page.status_code == 200
        assert "Newsletter V2" in page.text
        assert "Cognitive Analyzer" in page.text
        root = "/api/debug/guard/admin/glide-quality"
        unauthorized = await client.get(root + "?guard_type=cognitive")
        assert unauthorized.status_code == 401
        cookies = {"wls": session_id}
        cognitive = await client.get(root + "?guard_type=cognitive", cookies=cookies)
        assert cognitive.status_code == 200
        assert cognitive.json()["analyzer_prompt_version"] is None
        newsletter = await client.get(root + "?guard_type=newsletter", cookies=cookies)
        assert newsletter.status_code == 200
        assert newsletter.json()["analyzer_prompt_version"].startswith("newsletter-v2")
        bad = await client.get(
            root + "?guard_type=cognitive&period=bogus", cookies=cookies
        )
        assert bad.status_code == 422
        bad = await client.get(root + "?guard_type=security", cookies=cookies)
        assert bad.status_code == 422


async def test_frozen_glide_study_route_requires_admin_and_selects_only_study() -> None:
    class Studies:
        async def status(self, guard_type):
            return {
                "guard_type": guard_type,
                "next_sample_id": "pilot-sample",
                "selected": 100,
            }

    sessions = InMemoryWaitingListSessionRepository()
    tokens = WaitingListTokenService(sessions)
    session_id, _ = await tokens.issue(user_id="admin")
    async with _client(
        FakeOperationsService(),
        tokens,
        admin_user_ids={"admin"},
        glide_studies=Studies(),
    ) as client:
        root = "/api/debug/guard/admin/glide-studies"
        assert (await client.get(root + "?guard_type=cognitive")).status_code == 401
        cookies = {"wls": session_id}
        for guard in ("cognitive", "newsletter"):
            response = await client.get(root + "?guard_type=" + guard, cookies=cookies)
            assert response.status_code == 200
            assert response.json()["guard_type"] == guard
            assert response.json()["next_sample_id"] == "pilot-sample"
        page = await client.get("/debug/guard/quality")
        assert root in page.text
        assert "Uniform calibration pilot".lower() in page.text.lower()
