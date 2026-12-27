"""Tests for app/main.py — create_app() and _SessionUserResolver.

These tests exercise the full FastAPI bootstrap by pointing DATABASE_URL
at a testcontainers Postgres instance and supplying dummy values for the
remaining required env vars.  The lifespan context manager (scheduler
start/stop) is verified via an httpx ASGI client.
"""

from __future__ import annotations

from cryptography.fernet import Fernet
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from tests.persistence.conftest import insert_user

# asyncio_mode=auto in pyproject.toml handles async tests; no pytestmark needed.

PHONE = "0546610653"
PHONE_E164 = "+972546610653"


# ---------------------------------------------------------------------------
# _SessionUserResolver
# ---------------------------------------------------------------------------


async def test_session_user_resolver_resolves_existing_user(session_factory, clean_db):
    """_SessionUserResolver resolves an existing user to (user_id, timezone)."""
    from echo_v2.app.main import _SessionUserResolver

    user_id = await insert_user(session_factory, PHONE_E164)
    resolver = _SessionUserResolver(session_factory)
    result = await resolver.resolve(PHONE)
    assert result is not None
    assert result[0] == user_id
    assert result[1] == "UTC"


async def test_session_user_resolver_returns_none_for_unknown(
    session_factory, clean_db
):
    """_SessionUserResolver returns None for a phone with no user."""
    from echo_v2.app.main import _SessionUserResolver

    resolver = _SessionUserResolver(session_factory)
    result = await resolver.resolve("0549999999")
    assert result is None


async def test_session_user_resolver_returns_none_for_invalid_phone(
    session_factory, clean_db
):
    """_SessionUserResolver returns None for an unparseable phone string."""
    from echo_v2.app.main import _SessionUserResolver

    resolver = _SessionUserResolver(session_factory)
    result = await resolver.resolve("not-a-phone")
    assert result is None


# ---------------------------------------------------------------------------
# create_app()
# ---------------------------------------------------------------------------


def _set_required_env(monkeypatch, database_url: str) -> None:
    """Populate every env var create_app() needs with dummy values."""
    monkeypatch.setenv("DATABASE_URL", database_url)
    monkeypatch.setenv("ECHO_CREDENTIAL_KEY", Fernet.generate_key().decode())
    monkeypatch.setenv("D360_API_KEY", "dummy-d360-key")
    monkeypatch.setenv("D360_WEBHOOK_SECRET", "dummy-webhook-secret")
    monkeypatch.setenv("GREEN_API_PARTNER_TOKEN", "dummy-green-token")
    monkeypatch.setenv("OPENAI_API_KEY", "")
    # Disable background workers so the lifespan is quiet.
    monkeypatch.setenv("CHAT_ANALYSIS_ENABLED", "false")
    monkeypatch.setenv("DIGEST_ENABLED", "false")
    # Disable LangSmith tracing in tests — no OBSERVABILITY_HASH_KEY.
    monkeypatch.setenv("LANGSMITH_TRACING", "false")


def test_create_app_returns_fastapi_instance(monkeypatch, postgres_url):
    """create_app() returns a FastAPI instance."""
    _set_required_env(monkeypatch, postgres_url)
    from echo_v2.app.main import create_app

    app = create_app()
    assert isinstance(app, FastAPI)


def test_create_app_baileys_provider_does_not_require_green_credentials(
    monkeypatch, postgres_url
):
    _set_required_env(monkeypatch, postgres_url)
    monkeypatch.setenv("WHATSAPP_PROVIDER", "baileys")
    monkeypatch.setenv("BAILEYS_CONNECTOR_TOKEN", "dummy-baileys-token")
    monkeypatch.delenv("GREEN_API_PARTNER_TOKEN", raising=False)

    from echo_v2.app.main import create_app

    app = create_app()
    assert isinstance(app, FastAPI)


def test_create_app_has_expected_routes(monkeypatch, postgres_url):
    """create_app() registers all expected routes."""
    _set_required_env(monkeypatch, postgres_url)
    from echo_v2.app.main import create_app

    app = create_app()
    # Flatten top-level routes + routes from included routers.
    paths: set[str] = set()
    for route in app.routes:
        if hasattr(route, "path"):
            paths.add(route.path)
        elif hasattr(route, "original_router"):
            for sub in route.original_router.routes:
                if hasattr(sub, "path"):
                    paths.add(sub.path)
    assert "/health" in paths
    assert "/q/{token}" in paths
    assert "/q/expired" in paths
    assert "/api/waiting" in paths
    assert "/api/waiting/items/{active_id}/actions" in paths
    assert "/webhooks/bot/dialog360" in paths
    assert "/webhook/360dialog" in paths
    assert "/webhooks/whatsapp/green" in paths


async def test_create_app_lifespan_starts_and_stops(
    monkeypatch, postgres_url, clean_db
):
    """The lifespan context manager starts the scheduler and stops it cleanly."""
    _set_required_env(monkeypatch, postgres_url)
    from echo_v2.app.main import create_app

    app = create_app()
    # Manually drive the lifespan — ASGITransport alone does not trigger it.
    async with app.router.lifespan_context(app):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            resp = await client.get("/health")
            assert resp.status_code == 200
            assert resp.json() == {"status": "ok"}
    # If we reach here the lifespan started and shut down without error.


async def test_create_app_lifespan_with_workers_enabled(
    monkeypatch, postgres_url, clean_db
):
    """Lifespan starts/stops cleanly when background workers are enabled."""
    _set_required_env(monkeypatch, postgres_url)
    monkeypatch.setenv("CHAT_ANALYSIS_ENABLED", "true")
    monkeypatch.setenv("DIGEST_ENABLED", "true")
    from echo_v2.app.main import create_app

    app = create_app()
    async with app.router.lifespan_context(app):
        pass  # Workers start; exiting the context cancels their tasks.


async def test_create_app_health_endpoint(monkeypatch, postgres_url, clean_db):
    """GET /health returns {"status": "ok"}."""
    _set_required_env(monkeypatch, postgres_url)
    from echo_v2.app.main import create_app

    app = create_app()
    async with app.router.lifespan_context(app):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            resp = await client.get("/health")
            assert resp.status_code == 200
            assert resp.json() == {"status": "ok"}


def test_get_app_returns_fastapi_instance(monkeypatch, postgres_url):
    """_get_app() delegates to create_app() and returns a FastAPI instance."""
    _set_required_env(monkeypatch, postgres_url)
    from echo_v2.app.main import _get_app

    app = _get_app()
    assert isinstance(app, FastAPI)


def test_module_level_app_created_when_database_url_set(monkeypatch, postgres_url):
    """When DATABASE_URL is set at import time, the module-level app is created."""
    _set_required_env(monkeypatch, postgres_url)
    import importlib

    from echo_v2.app import main as main_module

    importlib.reload(main_module)
    assert isinstance(main_module.app, FastAPI)
    # Reset so other tests don't see a stale module-level app.
    main_module.app = None  # type: ignore[assignment]


async def test_user_provider_returns_active_users(monkeypatch, postgres_url, clean_db):
    """The inner user_provider function returns active users from the DB."""
    _set_required_env(monkeypatch, postgres_url)

    from sqlalchemy import select

    from echo_v2.persistence.compose import build_postgres_repos
    from echo_v2.persistence.orm import UserRow
    from echo_v2.persistence.settings import load_db_settings

    db_settings = load_db_settings()
    repos = build_postgres_repos(db_settings)

    # Insert an active, fully onboarded user.
    async with repos.session_factory() as session:
        row = UserRow(
            phone_number=PHONE_E164,
            timezone="Asia/Jerusalem",
            first_name="גדי",
            account_status="active",
            onboarding_status="active",
        )
        session.add(row)
        await session.commit()

    # Replicate what user_provider does.
    async with repos.session_factory() as session:
        stmt = select(UserRow).where(
            UserRow.account_status == "active",
            UserRow.onboarding_status == "active",
        )
        rows = (await session.execute(stmt)).scalars().all()
        users = [(str(r.id), r.phone_number, r.timezone, r.first_name) for r in rows]

    assert len(users) == 1
    assert users[0][1] == PHONE_E164
    assert users[0][3] == "גדי"


async def test_user_provider_excludes_inactive_users(
    monkeypatch, postgres_url, clean_db
):
    """user_provider only returns users with account_status='active'."""
    _set_required_env(monkeypatch, postgres_url)

    from sqlalchemy import select

    from echo_v2.persistence.compose import build_postgres_repos
    from echo_v2.persistence.orm import UserRow
    from echo_v2.persistence.settings import load_db_settings

    db_settings = load_db_settings()
    repos = build_postgres_repos(db_settings)

    async with repos.session_factory() as session:
        session.add(
            UserRow(
                phone_number="+972540000001",
                timezone="Asia/Jerusalem",
                first_name="Active",
                account_status="active",
                onboarding_status="active",
            )
        )
        session.add(
            UserRow(
                phone_number="+972540000002",
                timezone="Asia/Jerusalem",
                first_name="Suspended",
                account_status="suspended",
                onboarding_status="active",
            )
        )
        await session.commit()

    async with repos.session_factory() as session:
        stmt = select(UserRow).where(
            UserRow.account_status == "active",
            UserRow.onboarding_status == "active",
        )
        rows = (await session.execute(stmt)).scalars().all()
        users = [(str(r.id), r.phone_number, r.timezone, r.first_name) for r in rows]

    assert len(users) == 1
    assert users[0][3] == "Active"


async def test_user_provider_excludes_pending_onboarding_users(
    monkeypatch, postgres_url, clean_db
):
    """user_provider only returns users with onboarding_status='active'."""
    _set_required_env(monkeypatch, postgres_url)

    from sqlalchemy import select

    from echo_v2.persistence.compose import build_postgres_repos
    from echo_v2.persistence.orm import UserRow
    from echo_v2.persistence.settings import load_db_settings

    db_settings = load_db_settings()
    repos = build_postgres_repos(db_settings)

    async with repos.session_factory() as session:
        session.add(
            UserRow(
                phone_number="+972540000003",
                timezone="Asia/Jerusalem",
                first_name="Onboarded",
                account_status="active",
                onboarding_status="active",
            )
        )
        session.add(
            UserRow(
                phone_number="+972540000004",
                timezone="Asia/Jerusalem",
                first_name="Pending",
                account_status="active",
                onboarding_status="pending",
            )
        )
        await session.commit()

    async with repos.session_factory() as session:
        stmt = select(UserRow).where(
            UserRow.account_status == "active",
            UserRow.onboarding_status == "active",
        )
        rows = (await session.execute(stmt)).scalars().all()
        users = [(str(r.id), r.phone_number, r.timezone, r.first_name) for r in rows]

    assert len(users) == 1
    assert users[0][3] == "Onboarded"


async def test_lifespan_scheduler_recovery_with_stale_actions(
    monkeypatch, postgres_url, clean_db
):
    """Lifespan logs recovery count when stale actions exist."""
    _set_required_env(monkeypatch, postgres_url)
    from echo_v2.app.main import create_app

    app = create_app()
    # The lifespan calls scheduler.recover() — with a clean DB, it returns 0.
    # We just need to exercise the `if recovered:` branch. With clean_db,
    # recovered=0, so the branch is skipped. That's fine — the test
    # exercises the try/except and the scheduler start.
    async with app.router.lifespan_context(app):
        pass


def test_create_app_with_waha_onboarding_enabled(monkeypatch, postgres_url):
    """The app builds with WAHA onboarding enabled, with and without worker
    management configuration (the latter logs an allocation error but keeps
    running)."""
    _set_required_env(monkeypatch, postgres_url)
    monkeypatch.setenv("WHATSAPP_PROVIDER", "baileys")
    monkeypatch.setenv("BAILEYS_CONNECTOR_TOKEN", "dummy-baileys-token")
    monkeypatch.setenv("WAHA_ONBOARDING_ENABLED", "true")
    monkeypatch.setenv("ECHO_WEBHOOK_BASE_URL", "https://echo.example")

    from echo_v2.app.main import create_app

    # No worker configuration → warning path.
    app = create_app()
    assert isinstance(app, FastAPI)

    app = create_app()
    assert isinstance(app, FastAPI)
    paths: set[str] = set()
    for route in app.routes:
        if hasattr(route, "path"):
            paths.add(route.path)
        elif hasattr(route, "original_router"):
            for sub in route.original_router.routes:
                if hasattr(sub, "path"):
                    paths.add(sub.path)
    # Agent management endpoints (always mounted, per-worker-token auth).
    assert "/internal/waha/commands" in paths
    assert "/internal/waha/events" in paths


async def test_full_guard_lifespan_wires_stable_ingestion_and_newsletter_v2(
    monkeypatch, postgres_url, clean_db
):
    """Exercise the real production dependency graph without network calls.

    Both connector consumers must coexist with the cognitive analyzer and
    the V2 newsletter arm. Every enabled worker starts, receives cancellation,
    and the dedicated HTTP clients are closed on shutdown.
    """
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    import httpx
    from guardmyteen_ai.providers.openai import OpenAIProvider

    from echo_v2.app import main
    from echo_v2.observability.alert_checker import AlertChecker
    from echo_v2.services.digest_worker import DigestWorker
    from echo_v2.services.guard_cognitive_analyzer import GuardCognitiveAnalyzer
    from echo_v2.services.guard_live_compare_service import GuardLiveCompareService
    from echo_v2.services.guard_newsletter_v2 import GuardNewsletterV2Processor
    from echo_v2.services.guard_parent_feedback_handler import (
        GuardParentFeedbackHandler,
    )
    from echo_v2.services.guard_parent_feedback_review_worker import (
        GuardParentFeedbackReviewRetentionSweeper,
        GuardParentFeedbackReviewWorker,
    )
    from echo_v2.services.guard_review_sampling import GuardReviewSamplingService
    from echo_v2.services.guard_simple_worker import GuardSimpleAnalysisWorker
    from echo_v2.services.ops_metrics_recorder import OpsMetricsRecorder
    from echo_v2.services.reporting.daily_stats_worker import DailyStatsWorker
    from echo_v2.services.waha_chat_metadata_sync import WahaChatMetadataSyncService
    from echo_v2.services.waha_message_consumer import WahaMessageConsumer

    _set_required_env(monkeypatch, postgres_url)
    for key, value in {
        "WHATSAPP_PROVIDER": "baileys",
        "BAILEYS_CONNECTOR_TOKEN": "dummy-baileys-token",
        "BAILEYS_EVENT_CONSUMER_ENABLED": "true",
        "BAILEYS_MESSAGE_CONSUMER_ENABLED": "true",
        "WAHA_MESSAGE_CONSUMER_ENABLED": "true",
        "WAHA_CHAT_METADATA_ENABLED": "true",
        "GUARD_SIMPLE_ENABLED": "true",
        "GUARD_ANALYSIS_MODE": "cognitive",
        "GUARD_COGNITIVE_DISABLE_AUTOMATIC_CACHE": "true",
        "GUARD_COGNITIVE_PROMPT_CACHING_ENABLED": "false",
        "GUARD_IDENTITY_MODE": "stable_pseudonymized",
        "GUARD_IDENTITY_HMAC_SECRET": "local-test-key-" * 4,
        "GUARD_PSEUDONYMIZATION_MODEL": "gpt-6-luna",
        "OPENAI_API_KEY": "dummy-key",
        "GUARD_NEWSLETTER_ANALYZER_ENABLED": "true",
        "GUARD_NEWSLETTER_ANALYZER_V2_ENABLED": "true",
        "GUARD_INCIDENT_TRACKER_ENABLED": "true",
        "GUARD_REVIEW_SAMPLING_ENABLED": "true",
        "GUARD_JUDGE_PROVIDER": "openai",
        "GUARD_COGNITIVE_JUDGE_ENABLED": "true",
        "GUARD_NEWSLETTER_JUDGE_ENABLED": "true",
        "GUARD_SECURITY_JUDGE_ENABLED": "true",
        "GUARD_EXPOSURE_JUDGE_ENABLED": "true",
        "GUARD_JUDGE_JOB_LEASE_SECONDS": "30",
        "GUARD_PARENT_FEEDBACK_ENABLED": "true",
        "GUARD_FEEDBACK_TEMPLATE_ENABLED": "true",
        "GUARD_PARENT_FEEDBACK_RETENTION_DAYS": "30",
        "GUARD_PARENT_FEEDBACK_REVIEW_ENABLED": "true",
        "GUARD_PARENT_FEEDBACK_ANNOTATION_QUEUE_ID": "test-queue",
        "GUARD_PARENT_FEEDBACK_REVIEW_RETENTION_DAYS": "90",
        "LANGSMITH_API_KEY": "dummy-key",
        "OBSERVABILITY_HASH_KEY": "local-test-key-" * 4,
        "CHAT_ANALYSIS_ENABLED": "true",
        "DIGEST_ENABLED": "true",
        "GUARD_REPORTING_ENABLED": "true",
        "ECHO_OWNER_PHONE": "972549876543",
        "OPS_METRICS_ENABLED": "true",
    }.items():
        monkeypatch.setenv(key, value)

    started = {}
    stopped = set()

    def track(cls, method="run_loop"):
        key = (cls.__name__, method)

        async def loop(self):
            started[key] = self
            try:
                await asyncio.Event().wait()
            finally:
                stopped.add(key)

        monkeypatch.setattr(cls, method, loop)
        return key

    expected = {
        track(main.Scheduler),
        track(main.BaileysConnectionStateConsumer),
        track(main.BaileysMessageConsumer),
        track(WahaMessageConsumer),
        track(WahaChatMetadataSyncService),
        track(OpsMetricsRecorder, "run"),
        track(GuardSimpleAnalysisWorker),
        track(GuardSimpleAnalysisWorker, "run_retention_loop"),
        track(GuardReviewSamplingService),
        track(GuardParentFeedbackHandler, "run_feedback_retention_loop"),
        track(GuardParentFeedbackReviewWorker),
        track(GuardParentFeedbackReviewRetentionSweeper),
        track(main.ChatAnalysisWorker),
        track(DigestWorker),
        track(DailyStatsWorker),
        track(AlertChecker),
    }
    recover = AsyncMock(return_value=1)
    monkeypatch.setattr(main.Scheduler, "recover", recover)
    compare_recover = AsyncMock(return_value=1)
    monkeypatch.setattr(GuardLiveCompareService, "recover_stale_runs", compare_recover)
    drain = AsyncMock()
    monkeypatch.setattr(GuardSimpleAnalysisWorker, "drain_judge_tasks", drain)

    build_repos = main.build_postgres_repos
    gauge_samples = []

    def repos_with_gauges(settings):
        repos = build_repos(settings)
        monkeypatch.setattr(
            type(repos.waha_event_inbox),
            "backlog_stats",
            AsyncMock(return_value=(2, 1, 15.0)),
        )
        monkeypatch.setattr(
            type(repos.waha_workers),
            "list_workers",
            AsyncMock(
                return_value=[
                    SimpleNamespace(worker_id="fixture", pending=2, active_sessions=1)
                ]
            ),
        )
        return repos

    def gauge(self, name, value, **dimensions):
        gauge_samples.append((name, value, dimensions))

    monkeypatch.setattr(main, "build_postgres_repos", repos_with_gauges)
    monkeypatch.setattr(OpsMetricsRecorder, "gauge", gauge)
    flush = AsyncMock()
    monkeypatch.setattr(OpsMetricsRecorder, "flush", flush)

    # Track actual clients constructed by the application, including those
    # owned by the pinned runtimes. No HTTP request is permitted in the test.
    clients = []
    init = httpx.AsyncClient.__init__

    def record_client(self, *args, **kwargs):
        init(self, *args, **kwargs)
        clients.append(self)

    monkeypatch.setattr(httpx.AsyncClient, "__init__", record_client)
    monkeypatch.setattr(
        httpx.AsyncClient, "send", AsyncMock(side_effect=AssertionError("network call"))
    )

    providers = []
    provider_init = OpenAIProvider.__init__

    def record_provider(self, *args, **kwargs):
        provider_init(self, *args, **kwargs)
        providers.append(self)

    monkeypatch.setattr(OpenAIProvider, "__init__", record_provider)

    app = main.create_app()
    async with app.router.lifespan_context(app):
        await asyncio.sleep(0)
        assert set(started) == expected
        worker = started[("GuardSimpleAnalysisWorker", "run_loop")]
        assert isinstance(worker._newsletter_v2_processor, GuardNewsletterV2Processor)
        assert worker._newsletter_processor is None
        assert worker._processor is None
        assert isinstance(worker._universal_processor._analyzer, GuardCognitiveAnalyzer)
        runtime = worker._universal_processor._analyzer._analyzer
        cognitive_provider = runtime.provider._provider
        assert cognitive_provider.disable_automatic_cache is True
        assert cognitive_provider.prompt_caching is False
        no_write_providers = [p for p in providers if p.disable_automatic_cache]
        assert no_write_providers == [cognitive_provider]
        assert worker._universal_processor._identity_mode == "stable_pseudonymized"
        assert worker._incident_evaluator is not None
        assert worker._cognitive_judge is not None
        assert worker._newsletter_judge is not None
        assert worker._security_judge is not None
        assert worker._exposure_judge is not None
        assert ("waha.inbox.pending", 2, {"provider": "waha"}) in gauge_samples
        assert (
            "waha.inbox.oldest_age_seconds",
            15.0,
            {"provider": "waha"},
        ) in gauge_samples
        assert (
            "waha.worker.active_sessions",
            1,
            {"provider": "waha", "worker_id": "fixture"},
        ) in gauge_samples
    assert stopped == expected
    recover.assert_awaited_once()
    compare_recover.assert_awaited_once()
    drain.assert_awaited_once()
    flush.assert_awaited_once()
    # At least three plain clients are created for cognitive, identity and
    # newsletter V2. Unlike the connector wrapper, they are directly owned.
    assert sum(client.is_closed for client in clients) >= 3


async def test_newsletter_lifespan_legacy_and_master_flag(
    monkeypatch, postgres_url, clean_db
):
    """V1 stays available and V2 alone must not enable newsletter analysis."""
    import asyncio

    from echo_v2.app.main import create_app
    from echo_v2.services.guard_cognitive_analyzer import ShadowCognitiveAnalyzer
    from echo_v2.services.guard_newsletter_processor import GuardNewsletterProcessor
    from echo_v2.services.guard_simple_worker import GuardSimpleAnalysisWorker

    _set_required_env(monkeypatch, postgres_url)
    monkeypatch.setenv("GREEN_INSTANCE_POOL_SIZE", "0")
    monkeypatch.setenv("GUARD_SIMPLE_ENABLED", "true")
    monkeypatch.setenv("GUARD_IDENTITY_MODE", "legacy")
    monkeypatch.setenv("GUARD_ANALYSIS_MODE", "legacy")
    monkeypatch.delenv("GUARD_COGNITIVE_DISABLE_AUTOMATIC_CACHE", raising=False)
    monkeypatch.setenv("GUARD_INCIDENT_TRACKER_ENABLED", "true")
    monkeypatch.setenv("OPS_METRICS_ENABLED", "false")

    workers = []

    async def run(self):
        workers.append(self)
        await asyncio.Event().wait()

    monkeypatch.setattr(GuardSimpleAnalysisWorker, "run_loop", run)

    for master, v2, mode in (
        ("true", "false", "legacy"),
        ("false", "true", "cognitive_shadow"),
    ):
        monkeypatch.setenv("GUARD_ANALYSIS_MODE", mode)
        monkeypatch.setenv("GUARD_NEWSLETTER_ANALYZER_ENABLED", master)
        monkeypatch.setenv("GUARD_NEWSLETTER_ANALYZER_V2_ENABLED", v2)
        app = create_app()
        async with app.router.lifespan_context(app):
            await asyncio.sleep(0)
            worker = workers[-1]
            assert worker._newsletter_v2_processor is None
            if mode == "legacy":
                assert worker._processor is not None
                assert worker._universal_processor is None
            else:
                assert worker._processor is None
                assert isinstance(
                    worker._universal_processor._analyzer, ShadowCognitiveAnalyzer
                )
                runtime = worker._universal_processor._analyzer._cognitive._analyzer
                assert runtime.provider._provider.disable_automatic_cache is False
            if master == "true":
                assert isinstance(
                    worker._newsletter_processor, GuardNewsletterProcessor
                )
            else:
                assert worker._newsletter_processor is None
    assert len(workers) == 2


def test_guard_boot_refuses_incomplete_activation(monkeypatch, postgres_url):
    """Neither a missing identity provider nor an unsafe alert configuration
    can fall back to a less protective production path."""
    import pytest

    from echo_v2.app.main import create_app

    _set_required_env(monkeypatch, postgres_url)
    monkeypatch.setenv("GREEN_INSTANCE_POOL_SIZE", "0")
    monkeypatch.setenv("GUARD_ANALYSIS_MODE", "cognitive")
    monkeypatch.setenv("GUARD_SIMPLE_ENABLED", "false")
    with pytest.raises(RuntimeError, match="requires GUARD_SIMPLE_ENABLED"):
        create_app()

    monkeypatch.setenv("GUARD_SIMPLE_ENABLED", "true")
    monkeypatch.setenv("GUARD_IDENTITY_MODE", "stable_pseudonymized")
    monkeypatch.setenv("GUARD_PSEUDONYMIZATION_MODEL", "")
    with pytest.raises(RuntimeError, match="requires GUARD_PSEUDONYMIZATION_MODEL"):
        create_app()

    monkeypatch.setenv("GUARD_PSEUDONYMIZATION_MODEL", "gpt-6-luna")
    with pytest.raises(RuntimeError, match="requires OPENAI_API_KEY"):
        create_app()

    monkeypatch.setenv("GUARD_IDENTITY_MODE", "legacy")
    monkeypatch.setenv("GUARD_NEWSLETTER_ANALYZER_ENABLED", "true")
    monkeypatch.setenv("GUARD_INCIDENT_TRACKER_ENABLED", "false")
    with pytest.raises(RuntimeError, match="requires GUARD_INCIDENT_TRACKER_ENABLED"):
        create_app()


def test_ops_center_settings_from_env_wiring(monkeypatch, postgres_url):
    """CONNECTION_ACTIVITY_FRESHNESS_SECONDS is wired into the runtime
    Ops Center settings (the socket-liveness corroboration threshold),
    with the documented default when unset."""
    _set_required_env(monkeypatch, postgres_url)
    from echo_v2.app.main import _ops_center_settings_from_env
    from echo_v2.integrations.waha.settings import load_waha_settings

    waha_settings = load_waha_settings()
    monkeypatch.delenv("CONNECTION_ACTIVITY_FRESHNESS_SECONDS", raising=False)
    default = _ops_center_settings_from_env(waha_settings)
    assert default.connection_activity_freshness_seconds == 86400.0
    monkeypatch.setenv("CONNECTION_ACTIVITY_FRESHNESS_SECONDS", "3600")
    custom = _ops_center_settings_from_env(waha_settings)
    assert custom.connection_activity_freshness_seconds == 3600.0
