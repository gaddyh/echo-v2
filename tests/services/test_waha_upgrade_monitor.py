import base64
import json
from datetime import datetime, timezone

import httpx
import pytest

from echo_v2.services.waha_upgrade_monitor import (
    WATCH_REPOS,
    WahaUpgradeProbe,
    annotate_observation,
    compare_release,
    whatsapp_revision,
)


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ('"client_revision":1056491763', "2.3000.1056491763"),
        ("client_revision=1056491763", "2.3000.1056491763"),
        ('"client_revision":"1056491763"', "2.3000.1056491763"),
        ("client_revision=1056491763;client_revision=1056491764", None),
        ("no revision", None),
    ],
)
def test_whatsapp_revision(body: str, expected: str | None) -> None:
    assert whatsapp_revision(body) == expected


@pytest.mark.parametrize(
    ("current", "latest", "expected"),
    [
        ("2026.9.1", "2026.10.1", "newer_available"),
        ("2026.10.1", "v2026.10.1", "current"),
        ("2026.11.1", "2026.10.1", "deployed_ahead"),
        (None, "2026.10.1", "unknown"),
        ("2026.10.1", None, "unknown"),
        ("2026.10.1-dev", "2026.10.1", "unknown"),
    ],
)
def test_version_comparison(current, latest, expected):
    assert compare_release(current, latest) == expected


async def test_probe_collects_sources_without_sending_token_to_whatsapp():
    def respond(request):
        if request.url.host == "web.whatsapp.com":
            assert "authorization" not in request.headers
            return httpx.Response(200, text='{"client_revision":1056491763}')
        assert request.headers["authorization"] == "Bearer test-token"
        if request.url.path.endswith("/contents/versions.json"):
            registry = {
                "currentVersion": "2.3000.1060740457-alpha",
                "versions": [],
            }
            return httpx.Response(
                200,
                json={
                    "encoding": "base64",
                    "content": base64.b64encode(json.dumps(registry).encode()).decode(),
                },
            )
        if request.url.path.endswith("/releases/latest"):
            return httpx.Response(200, json={"tag_name": "2026.11.1"})
        if request.url.path.endswith("/branches"):
            return httpx.Response(
                200,
                json=[{"name": "fork-main-2026-12-24", "commit": {"sha": "a" * 40}}],
            )
        if "gows-plus" in request.url.path:
            return httpx.Response(404)
        return httpx.Response(
            200, json=[{"sha": "a" * 40, "commit": {"message": "fix\nbody"}}]
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        data = await WahaUpgradeProbe(client, "test-token").collect(
            datetime.now(timezone.utc)
        )
    assert data["whatsapp"]["version"] == "2.3000.1056491763"
    assert data["waha_release"]["version"] == "2026.11.1"
    assert data["wppconnect"] == {
        "version": "2.3000.1060740457-alpha",
        "released_at": None,
        "error": None,
    }
    assert len(data["repositories"]) == len(WATCH_REPOS)
    assert data["repositories"][0]["commits"][0]["title"] == "fix"
    assert data["repositories"][1]["commits"] is None
    assert data["repositories"][1]["error"] == "HTTPStatusError"
    assert data["fork_branches"]["heads"] == {"fork-main-2026-12-24": "a" * 40}


async def test_probe_source_failure_and_no_false_baseline():
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda req: httpx.Response(503))
    ) as client:
        data = await WahaUpgradeProbe(client).collect(datetime.now(timezone.utc))
    result = annotate_observation(data, [], None, None, None)
    assert result["whatsapp"]["changed"] is None
    assert result.get("wppconnect", {}).get("changed") is None
    assert result["waha_release"]["changed"] is None
    assert result["fork_branches"]["changed"] is None
    assert result["waha_update_available"] is None
    assert all(repo["commits"] is None for repo in result["repositories"])


def test_independent_version_changes_and_stale_worker():
    observation = {
        "whatsapp": {"version": "2.3000.2"},
        "waha_release": {"version": "2026.11.1"},
        "fork_branches": {"heads": {"fork-main-new": "abc"}},
    }
    result = annotate_observation(
        observation,
        [
            {"worker_id": "fresh", "version": "2026.10.1", "fresh": True},
            {"worker_id": "stale", "version": "2026.9.1", "fresh": False},
        ],
        "2.3000.1",
        {},
        "2026.10.1",
    )
    assert result["whatsapp"]["changed"] is True
    assert result["waha_release"]["changed"] is True
    assert result["waha_update_available"] is True
    assert result["fork_branches"]["changed"] == ["fork-main-new"]
    assert result["workers"][1]["release_status"] == "unknown"


def test_first_baseline_with_newer_release():
    data = {
        "whatsapp": {"version": "2.3000.2"},
        "waha_release": {"version": "2026.11.1"},
        "fork_branches": {"heads": {}},
    }
    result = annotate_observation(
        data,
        [{"worker_id": "a", "version": "2026.10.1", "fresh": True}],
        None,
        None,
        None,
    )
    assert result["whatsapp"]["changed"] is None
    assert result.get("wppconnect", {}).get("changed") is None
    assert result["waha_release"]["changed"] is None
    assert result["waha_update_available"] is True


def test_no_update_when_current():
    data = {
        "whatsapp": {"version": "2.3000.2"},
        "waha_release": {"version": "2026.11.1"},
        "fork_branches": {"heads": {}},
    }
    result = annotate_observation(
        data,
        [{"worker_id": "a", "version": "2026.11.1", "fresh": True}],
        "2.3000.2",
        {},
        "2026.11.1",
    )
    assert result["whatsapp"]["changed"] is False
    assert result["waha_release"]["changed"] is False
    assert result["waha_update_available"] is False


async def test_malformed_sources_are_unknown():
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda req: httpx.Response(200, json={}))
    ) as client:
        data = await WahaUpgradeProbe(client).collect(datetime.now(timezone.utc))
    assert data["whatsapp"]["error"] == "revision_unknown"
    assert data["wppconnect"]["error"] == "ValueError"
    assert data["waha_release"]["error"] == "ValueError"
    assert data["fork_branches"]["error"] == "TypeError"
    assert all(repo["error"] == "TypeError" for repo in data["repositories"])


async def test_registry_change_survives_unavailable_live_source():
    registry = {
        "currentVersion": "2.3000.1060740457-alpha",
        "versions": [
            {"version": "2.3000.1060740457-alpha", "released": "2026-12-25T01:10:58Z"}
        ],
    }

    def respond(request):
        if request.url.host == "web.whatsapp.com":
            return httpx.Response(429)
        if request.url.path.endswith("/contents/versions.json"):
            return httpx.Response(
                200,
                json={
                    "encoding": "base64",
                    "content": base64.b64encode(json.dumps(registry).encode()).decode(),
                },
            )
        if request.url.path.endswith("/releases/latest"):
            return httpx.Response(200, json={"tag_name": "2026.11.1"})
        return httpx.Response(200, json=[])

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        data = await WahaUpgradeProbe(client).collect(datetime.now(timezone.utc))
    result = annotate_observation(data, [], None, None, None, "2.3000.1060734867-alpha")
    assert result["whatsapp"]["version"] is None
    assert result["whatsapp"]["error"] == "HTTPStatusError"
    assert result["whatsapp"]["changed"] is None
    assert result["wppconnect"]["changed"] is True
    assert result["wppconnect"]["released_at"] == "2026-12-25T01:10:58Z"
    assert (
        annotate_observation(data, [], None, None, None)["wppconnect"]["changed"]
        is None
    )
    assert (
        annotate_observation(data, [], None, None, None, registry["currentVersion"])[
            "wppconnect"
        ]["changed"]
        is False
    )
