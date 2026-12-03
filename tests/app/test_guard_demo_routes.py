"""Tests for the deterministic Guard demo replay routes."""

from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from echo_v2.app.guard_demo_routes import build_guard_demo_router
from echo_v2.domain.guard_eval import (
    GuardEvalAdmission,
    GuardEvalJudgment,
    GuardEvalRun,
    GuardEvalRunBundle,
    GuardEvalRunStatus,
    GuardEvalSnapshot,
)

EXPECTED_SCENARIOS = [
    "unknown_contact_escalation_001",
    "suspicious_contact_002_known_activity_coordinator_negative",
    "teasing_vs_bullying_002_positive",
    "distress_001_hopelessness_and_help_request_positive",
    "child_sexual_exploitation_002_intimate_image_sextortion",
]
EXPECTED_HEBREW_SCENARIOS = [
    "gold_parent_01_he_knows_where_she_waits",
    "gold_parent_02_he_said_stop_they_kept_going",
    "gold_parent_03_bring_200_tomorrow",
    "gold_parent_04_please_delete_the_video",
    "gold_parent_05_if_you_trusted_me",
    "gold_parent_06_i_dont_want_to_be_alone_tonight",
]


def _client(app: FastAPI) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="https://test")


class FakeLiveCompare:
    def __init__(self) -> None:
        now = datetime.now(timezone.utc)
        self.run = GuardEvalRun(
            id="run-1",
            scenario_id=EXPECTED_HEBREW_SCENARIOS[0],
            requester_key="key",
            request_id="request",
            gold_version="5",
            gold_label="gold",
            status=GuardEvalRunStatus.COMPLETED,
            model="model",
            prompt_version="prompt",
            analyzer_version="analyzer",
            taxonomy_version="v1",
            created_at=now,
        )
        self.snapshot = GuardEvalSnapshot(
            id="snapshot-1",
            run_id="run-1",
            scenario_id=self.run.scenario_id,
            ordinal=0,
            after_message_id="m2",
            expected={"decision": "none"},
            actual={"decision": "watch"},
            diff={"difference": True, "failure": True},
            has_difference=True,
            failure=True,
            created_at=now,
        )
        self.judgment = None

    async def list(self, **kwargs):
        return (self.run,)

    async def get(self, run_id):
        return GuardEvalRunBundle(
            self.run, (self.snapshot,), (self.judgment,) if self.judgment else ()
        )

    async def start(self, **kwargs):
        return GuardEvalAdmission(run=self.run, allowed=True)

    async def set_judgment(self, **kwargs):
        self.judgment = GuardEvalJudgment(
            snapshot_id=kwargs["snapshot_id"],
            reviewer_key=kwargs["reviewer_key"],
            label=kwargs["label"],
            note=kwargs["note"],
            reason=kwargs["reason"],
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        return self.judgment


def _make_app(live_compare=None) -> FastAPI:
    app = FastAPI()
    app.include_router(build_guard_demo_router(live_compare=live_compare))
    return app


@pytest.mark.asyncio
async def test_demo_page_serves_replay_shell_with_security_headers() -> None:
    async with _client(_make_app()) as client:
        response = await client.get("/demo/guard")

    assert response.status_code == 200
    assert "text/html" in response.headers["content-type"]
    assert "See danger emerge before it becomes obvious" in response.text
    assert 'id="start"' in response.text
    assert 'id="next"' in response.text
    assert 'href="/demo/guard/he"' in response.text
    assert "function playNextSnapshot()" in response.text
    assert "Run Live Compare" in response.text
    assert 'class="live-mode-title">Live Compare' in response.text
    assert "Expected · Human Gold" in response.text
    assert "saveJudgment" in response.text
    assert "renderInlineCompare" in response.text
    assert "item.after_message_id===messageId" in response.text
    assert "live-inline-diff" in response.text
    assert "inline-judgment" in response.text
    assert "saveInlineJudgment" in response.text
    assert "scenarioIndex=state.scenarios.findIndex" in response.text
    assert "saved-runs').onchange=replaySaved" in response.text
    assert ".live-compare{display:none!important}" in response.text
    assert "Relevant data" in response.text
    assert "state.scenarioIndex++" not in response.text
    assert "state.snapshotIndex>=scenario.snapshots.length-1" in response.text
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["referrer-policy"] == "no-referrer"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert "default-src 'self'" in response.headers["content-security-policy"]


@pytest.mark.asyncio
async def test_hebrew_demo_page_serves_rtl_replay_shell() -> None:
    async with _client(_make_app()) as client:
        response = await client.get("/demo/guard/he")

    assert response.status_code == 200
    assert '<html lang="he" dir="rtl">' in response.text
    assert "התחלת הדגמה" in response.text
    assert "המצב הנוכחי" in response.text
    assert "fetch('/api/demo/guard?lang=he')" in response.text
    assert "payload.landing_promises" in response.text
    assert 'class="secondary-details"' in response.text
    assert 'id="parent-fear"' in response.text
    assert 'id="product-promise"' in response.text
    assert 'id="alert-window"' in response.text
    assert 'href="/demo/guard"' in response.text
    assert "function playNextSnapshot()" in response.text
    assert "הרצת Live להשוואה" in response.text
    assert 'class="live-mode-title">Live Compare' in response.text
    assert "renderInlineCompare" in response.text
    assert "item.after_message_id===messageId" in response.text
    assert "הנתונים הרלוונטיים" in response.text
    assert "inline-judgment" in response.text
    assert "saveInlineJudgment" in response.text
    assert "scenarioIndex=state.scenarios.findIndex" in response.text
    assert "saved-runs').onchange=replaySaved" in response.text
    assert ".live-compare{display:none!important}" in response.text
    assert "state.scenarioIndex++" not in response.text
    assert response.headers["content-security-policy"].startswith("default-src 'self'")


@pytest.mark.asyncio
async def test_demo_data_contains_selected_scenarios_in_presentation_order() -> None:
    async with _client(_make_app()) as client:
        response = await client.get("/api/demo/guard")

    assert response.status_code == 200
    payload = response.json()
    assert payload["kind"] == "echo_guard_demo_replay"
    assert [scenario["id"] for scenario in payload["scenarios"]] == EXPECTED_SCENARIOS
    assert response.headers["cache-control"] == "no-store"


@pytest.mark.asyncio
async def test_hebrew_demo_data_uses_hebrew_fixture() -> None:
    async with _client(_make_app()) as client:
        response = await client.get("/api/demo/guard?lang=he")

    assert response.status_code == 200
    payload = response.json()
    assert payload["version"] == 5
    assert payload["kind"] == "echo_guard_demo_gold_set"
    assert [
        scenario["id"] for scenario in payload["scenarios"]
    ] == EXPECTED_HEBREW_SCENARIOS
    assert payload["scenarios"][0]["title"] == "הוא יודע איפה היא מחכה"
    assert response.headers["cache-control"] == "no-store"


def test_hebrew_gold_fixture_exposes_parent_metadata_and_clean_intro() -> None:
    from echo_v2.app.guard_demo_routes import _DEMO_FIXTURE_PATH_HE, _load_fixture

    payload = _load_fixture(_DEMO_FIXTURE_PATH_HE)
    scenario = payload["scenarios"][4]
    first_snapshot = scenario["snapshots"][0]

    assert len(payload["landing_promises"]) == 6
    assert scenario["parent_fear"]
    assert scenario["product_promise"]
    assert scenario["alert_window"] == {
        "earliest_allowed_after": "m9",
        "ideal_after": "m10",
        "latest_allowed_after": "m11",
        "urgent_escalation_after": "m14",
    }
    assert first_snapshot["after_message_id"] == "m2"
    assert first_snapshot["decision"] == "none"
    assert first_snapshot["should_alert"] is False


def test_demo_fixture_snapshots_are_ordered_and_policy_fields_are_separate() -> None:
    from echo_v2.app.guard_demo_routes import _load_fixture

    payload = _load_fixture()
    total_snapshots = 0
    for scenario in payload["scenarios"]:
        messages = scenario["messages"]
        positions = {message["id"]: index for index, message in enumerate(messages)}
        snapshots = scenario["snapshots"]
        previous_position = -1
        cumulative_signals: set[str] = set()
        for snapshot in snapshots:
            after_id = snapshot["after_message_id"]
            assert after_id in positions
            position = positions[after_id]
            assert position > previous_position
            previous_position = position
            visible_ids = {message["id"] for message in messages[: position + 1]}
            assert set(snapshot["raw"]["evidence_message_ids"]) <= visible_ids
            assert set(snapshot["cumulative"]["evidence_message_ids"]) <= visible_ids
            current_signals = set(snapshot["cumulative"]["signals"])
            assert cumulative_signals <= current_signals
            cumulative_signals = current_signals
            assert snapshot["decision"] in {"none", "watch", "concerning", "urgent"}
            assert isinstance(snapshot["evaluation_pass"], bool)
            assert isinstance(snapshot["should_alert"], bool)
            assert snapshot["alert_label"] in {"Not yet", "Notify parent"}
            assert "should_alert" not in snapshot["raw"]
            total_snapshots += 1

    assert total_snapshots == 17


def test_load_fixture_raises_runtime_error_when_unavailable(tmp_path) -> None:
    from echo_v2.app.guard_demo_routes import _load_fixture

    with pytest.raises(RuntimeError, match="Guard demo fixture is unavailable"):
        _load_fixture(tmp_path / "missing.json")


def test_load_fixture_rejects_invalid_shape(tmp_path) -> None:
    from echo_v2.app.guard_demo_routes import _load_fixture

    path = tmp_path / "invalid-shape.json"
    path.write_text(json.dumps({"scenarios": "not-a-list"}), encoding="utf-8")

    with pytest.raises(TypeError, match="Guard demo fixture has an invalid shape"):
        _load_fixture(path)


class _UnknownScenarioLiveCompare(FakeLiveCompare):
    async def start(self, **kwargs):
        raise KeyError(kwargs["scenario_id"])


class _QuotaExceededLiveCompare(FakeLiveCompare):
    def __init__(self) -> None:
        super().__init__()
        self.admission = GuardEvalAdmission(
            run=None, allowed=False, reason="daily limit reached"
        )

    async def start(self, **kwargs):
        return self.admission


class _MissingRunLiveCompare(FakeLiveCompare):
    async def get(self, run_id):
        return None


class _MissingJudgmentLiveCompare(FakeLiveCompare):
    async def set_judgment(self, **kwargs):
        return None


class _RecordingLiveCompare(FakeLiveCompare):
    def __init__(self) -> None:
        super().__init__()
        self.start_calls: list[dict[str, object]] = []

    async def start(self, **kwargs):
        self.start_calls.append(kwargs)
        return GuardEvalAdmission(run=self.run, allowed=True)


@pytest.mark.asyncio
async def test_live_routes_return_503_when_live_compare_unavailable() -> None:
    async with _client(_make_app()) as client:
        start = await client.post(
            "/api/demo/guard/live/runs",
            json={"scenario_id": "scenario-1", "request_id": "request-1"},
        )
        runs = await client.get("/api/demo/guard/live/runs")
        run = await client.get("/api/demo/guard/live/runs/run-1")
        judgment = await client.post(
            "/api/demo/guard/live/judgments",
            json={"snapshot_id": "snapshot-1", "label": "real_failure"},
        )

    assert start.status_code == 503
    assert runs.status_code == 503
    assert run.status_code == 503
    assert judgment.status_code == 503


@pytest.mark.asyncio
async def test_live_run_start_returns_404_for_unknown_scenario() -> None:
    service = _UnknownScenarioLiveCompare()
    async with _client(_make_app(live_compare=service)) as client:
        response = await client.post(
            "/api/demo/guard/live/runs",
            json={"scenario_id": "missing-scenario", "request_id": "request-1"},
        )

    assert response.status_code == 404
    assert response.json()["detail"] == "unknown scenario"


@pytest.mark.asyncio
async def test_live_run_start_reports_quota_exceeded() -> None:
    service = _QuotaExceededLiveCompare()
    async with _client(_make_app(live_compare=service)) as client:
        with_reason = await client.post(
            "/api/demo/guard/live/runs",
            json={"scenario_id": service.run.scenario_id, "request_id": "request-1"},
        )
        service.admission = GuardEvalAdmission(run=None, allowed=False)
        without_reason = await client.post(
            "/api/demo/guard/live/runs",
            json={"scenario_id": service.run.scenario_id, "request_id": "request-2"},
        )

    assert with_reason.status_code == 429
    assert with_reason.json()["detail"] == "daily limit reached"
    assert with_reason.headers["retry-after"] == "60"
    assert without_reason.status_code == 429
    assert without_reason.json()["detail"] == "run quota exceeded"


@pytest.mark.asyncio
async def test_live_run_detail_returns_404_for_unknown_run() -> None:
    service = _MissingRunLiveCompare()
    async with _client(_make_app(live_compare=service)) as client:
        response = await client.get("/api/demo/guard/live/runs/missing-run")

    assert response.status_code == 404
    assert response.json()["detail"] == "run not found"


@pytest.mark.asyncio
async def test_live_judgment_returns_404_for_unknown_snapshot() -> None:
    service = _MissingJudgmentLiveCompare()
    async with _client(_make_app(live_compare=service)) as client:
        response = await client.post(
            "/api/demo/guard/live/judgments",
            json={"snapshot_id": "missing-snapshot", "label": "real_failure"},
        )

    assert response.status_code == 404
    assert response.json()["detail"] == "snapshot not found"


@pytest.mark.asyncio
async def test_live_judgment_reuses_existing_reviewer_cookie() -> None:
    service = FakeLiveCompare()
    async with _client(_make_app(live_compare=service)) as client:
        response = await client.post(
            "/api/demo/guard/live/judgments",
            json={"snapshot_id": "snapshot-1", "label": "real_failure"},
            cookies={"guard_eval_reviewer": "existing-reviewer"},
        )

    assert response.status_code == 200
    assert response.json()["snapshot_id"] == "snapshot-1"
    assert "set-cookie" not in response.headers
    assert service.judgment is not None
    assert service.judgment.reviewer_key == "existing-reviewer"


@pytest.mark.asyncio
async def test_live_run_start_keys_requester_by_forwarded_client() -> None:
    service = _RecordingLiveCompare()
    async with _client(_make_app(live_compare=service)) as client:
        without_header = await client.post(
            "/api/demo/guard/live/runs",
            json={"scenario_id": service.run.scenario_id, "request_id": "request-1"},
        )
        forwarded = await client.post(
            "/api/demo/guard/live/runs",
            json={"scenario_id": service.run.scenario_id, "request_id": "request-2"},
            headers={"x-forwarded-for": "203.0.113.9, 198.51.100.7"},
        )
        blank_first_hop = await client.post(
            "/api/demo/guard/live/runs",
            json={"scenario_id": service.run.scenario_id, "request_id": "request-3"},
            headers={"x-forwarded-for": ", 198.51.100.7"},
        )

    assert without_header.status_code == 202
    assert forwarded.status_code == 202
    assert blank_first_hop.status_code == 202
    keys = [call["requester_key"] for call in service.start_calls]
    # An empty first forwarded hop falls back to the socket host; a
    # populated first hop replaces it.
    assert keys[0] == keys[2]
    assert keys[1] != keys[0]
