"""Shared fixtures for Postgres persistence tests.

Spins up one PostgreSQL Testcontainer per pytest session, applies Alembic
migrations to head, and supplies independent session factories for tests.

Local vs CI behavior (per the approved plan):
* If Docker is unavailable locally, Postgres-dependent tests **skip** with a
  clear reason — existing unit tests remain runnable without Docker.
* In CI (``CI=true``), a failure to start the container or run migrations
  **fails the suite** rather than silently skipping. Silent skips in CI would
  hide regressions in the very persistence layer this milestone adds.
"""

from __future__ import annotations

import os
import shutil
import sys
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

# Make the repo root importable when pytest runs from tests/persistence/.
_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from echo_v2.persistence.credential_cipher import IdentityCredentialCipher
from echo_v2.persistence.db import run_migrations
from echo_v2.persistence.postgres_idempotency import (
    PostgresIdempotencyStore,
)
from echo_v2.persistence.postgres_scheduled_actions import (
    PostgresScheduledActionRepository,
)
from echo_v2.persistence.postgres_webhook_dedup import (
    PostgresWebhookDedupStore,
)
from echo_v2.persistence.postgres_whatsapp_connections import (
    PostgresWhatsAppConnectionRepository,
)
from echo_v2.persistence.unit_of_work import PostgresUnitOfWork

_IS_CI = os.environ.get("CI", "").lower() in ("1", "true", "yes")
_DOCKER_AVAILABLE = shutil.which("docker") is not None


def _docker_daemon_running() -> bool:
    """Check the Docker daemon is actually running, not just installed."""
    import subprocess

    if not _DOCKER_AVAILABLE:
        return False
    try:
        result = subprocess.run(
            ["docker", "info"],
            capture_output=True,
            timeout=10,
            check=False,
        )
        return result.returncode == 0
    except Exception:  # noqa: BLE001 — any failure means Docker is unavailable
        return False


def _skip_or_fail(reason: str) -> None:
    """Skip locally, fail in CI."""
    if _IS_CI:
        pytest.fail(f"Postgres persistence tests cannot run in CI: {reason}")
    pytest.skip(reason)


# --- session-scoped container + engine --------------------------------------


@pytest.fixture(scope="session")
def postgres_url() -> str:
    """Start a Postgres Testcontainer and return its async URL.

    Skips (locally) or fails (in CI) if Docker is unavailable.
    """
    if not _docker_daemon_running():
        _skip_or_fail("Docker daemon not available — skipping Postgres tests locally.")
        return ""  # unreachable, but keeps mypy happy

    from testcontainers.postgres import PostgresContainer

    container = PostgresContainer("postgres:16-alpine", driver="psycopg")
    try:
        container.start()
    except Exception as exc:  # noqa: BLE001 — any container failure is a skip/fail
        _skip_or_fail(f"Failed to start Postgres Testcontainer: {exc}")
        return ""  # unreachable

    # Use the container's JDBC-style URL but rewrite to SQLAlchemy async form.
    # PostgresContainer.get_connection_url() returns postgresql+psycopg://...
    sync_url = container.get_connection_url()
    # The async engine uses the same psycopg URL; create_async_engine handles it.
    async_url = sync_url

    # Apply migrations once, synchronously, against the sync URL.
    # Neutralize DATABASE_URL so load_dotenv() cannot leak an external DB
    # into the test process environment. (The env.py URL-precedence bug
    # itself is FIXED — run_migrations now passes the URL through
    # config.attributes, which always wins; see
    # tests/persistence/test_migration_url_precedence.py. This remains
    # defense-in-depth so no test ever touches an external DB at all.)
    saved_url = os.environ.get("DATABASE_URL")
    os.environ["DATABASE_URL"] = ""
    try:
        run_migrations(sync_url)
    except Exception as exc:  # noqa: BLE001 — any migration failure is a skip/fail
        container.stop()
        _skip_or_fail(f"Alembic migrations failed: {exc}")
        return ""  # unreachable
    finally:
        if saved_url is not None:
            os.environ["DATABASE_URL"] = saved_url
        else:
            os.environ.pop("DATABASE_URL", None)

    yield async_url

    container.stop()


@pytest_asyncio.fixture(scope="session")
async def engine(postgres_url: str):
    """Session-scoped async engine bound to the testcontainer."""
    eng = create_async_engine(postgres_url, pool_pre_ping=True)
    try:
        yield eng
    finally:
        await eng.dispose()


@pytest_asyncio.fixture
async def session_factory(engine) -> async_sessionmaker[AsyncSession]:
    """Per-test session factory. Each test gets fresh sessions."""
    return async_sessionmaker(engine, expire_on_commit=False)


@pytest_asyncio.fixture
async def clean_db(engine) -> AsyncIterator[None]:
    """Truncate all foundation tables before each test for isolation."""
    async with engine.begin() as conn:
        # Order matters: respect FK constraints (children first).
        await conn.exec_driver_sql(
            "TRUNCATE TABLE "
            "ops_digests, "
            "ops_metrics, "
            "waha_event_inbox, "
            "waha_workers, "
            "waha_sessions, "
            "waha_commands, "
            "waitlist_signups, "
            "guard_judge_review_events, "
            "guard_regression_candidate_decisions, "
            "guard_review_samples, "
            "guard_judge_evaluations, "
            "guard_eval_judgments, "
            "guard_eval_snapshots, "
            "guard_eval_runs, "
            "waiting_for_me_feedback, "
            "waiting_for_me_actions, "
            "chat_mutes, "
            "chat_not_interested_clicks, "
            "waiting_for_me_active, "
            "waiting_for_me_results, "
            "message_enrichments, "
            "pipeline_events, "
            "ai_usage_events, "
            "guard_analysis_attempts, "
            "guard_analysis_results, "
            "guard_simple_assessments, "
            "guard_exposure_assessments, "
            "guard_exposure_delivery, "
            "guard_exposure_delivery_outcomes, "
            "guard_parent_attention_delivery, "
            "guard_parent_attention_delivery_outcomes, "
            "guard_alert_evaluations, "
            "guard_alerts, "
            "guard_threshold_state, "
            "guard_chat_state, "
            "guard_reconnect_requests, "
            "guard_analysis_feedback_events, "
            "guard_analysis_feedback, "
            "guard_parent_feedback_events, "
            "guard_parent_feedback, "
            "guard_parent_feedback_review_jobs, "
            "guard_daily_stats, "
            "guard_participant_identities, "
            "guard_identity_key_checks, "
            "guard_external_entities, "
            "guard_external_entity_states, "
            "waha_ingestion_failures, "
            "alerted_incidents, "
            "messages, "
            "chats, "
            "daily_digests, "
            "scheduled_actions, "
            "baileys_connector_event_processing, "
            "idempotency_operations, "
            "provider_webhook_events, "
            "bot_webhook_events, "
            "contacts, "
            "whatsapp_connections, "
            "waiting_list_sessions, "
            "users "
            "RESTART IDENTITY CASCADE"
        )
        # The connector-owned schema is created per-test where needed; drop
        # any leftovers so tests start from a known state.
        await conn.exec_driver_sql("DROP SCHEMA IF EXISTS whatsapp_connector CASCADE")
    yield


# --- repository fixtures ----------------------------------------------------


@pytest_asyncio.fixture
async def connections_repo(
    session_factory, clean_db
) -> PostgresWhatsAppConnectionRepository:
    return PostgresWhatsAppConnectionRepository(
        session_factory, IdentityCredentialCipher()
    )


@pytest_asyncio.fixture
async def webhooks_repo(session_factory, clean_db) -> PostgresWebhookDedupStore:
    return PostgresWebhookDedupStore(session_factory)


@pytest_asyncio.fixture
async def bot_inbox(session_factory, clean_db):
    from echo_v2.app.webhooks.inbox import PostgresWebhookInbox

    return PostgresWebhookInbox(session_factory)


@pytest_asyncio.fixture
async def idempotency_repo(session_factory, clean_db) -> PostgresIdempotencyStore:
    return PostgresIdempotencyStore(session_factory, lease_seconds=2)


@pytest_asyncio.fixture
async def unit_of_work_factory(session_factory, clean_db):
    def _make() -> PostgresUnitOfWork:
        return PostgresUnitOfWork(
            session_factory, IdentityCredentialCipher(), lease_seconds=2
        )

    return _make


@pytest_asyncio.fixture
async def scheduled_actions_repo(
    session_factory, clean_db
) -> PostgresScheduledActionRepository:
    return PostgresScheduledActionRepository(session_factory)


@pytest_asyncio.fixture
async def messages_repo(session_factory, clean_db):
    from echo_v2.persistence.postgres_chat import PostgresMessageRepository

    return PostgresMessageRepository(session_factory)


@pytest_asyncio.fixture
async def chat_state_repo(session_factory, clean_db):
    from echo_v2.persistence.postgres_chat import PostgresChatStateRepository

    return PostgresChatStateRepository(session_factory)


@pytest_asyncio.fixture
async def feedback_repo(session_factory, clean_db):
    from echo_v2.persistence.postgres_feedback import (
        PostgresWaitingForMeFeedbackRepository,
    )

    return PostgresWaitingForMeFeedbackRepository(session_factory)


@pytest_asyncio.fixture
async def action_repo(session_factory, clean_db):
    from echo_v2.persistence.postgres_feedback import (
        PostgresWaitingForMeActionRepository,
    )

    return PostgresWaitingForMeActionRepository(session_factory)


@pytest_asyncio.fixture
async def mute_repo(session_factory, clean_db):
    from echo_v2.persistence.postgres_feedback import PostgresChatMuteRepository

    return PostgresChatMuteRepository(session_factory)


@pytest_asyncio.fixture
async def waiting_list_sessions_repo(session_factory, clean_db):
    from echo_v2.persistence.waiting_list_tokens import (
        PostgresWaitingListSessionRepository,
    )

    return PostgresWaitingListSessionRepository(session_factory)


@pytest_asyncio.fixture
async def active_repo(session_factory, clean_db):
    from echo_v2.persistence.postgres_chat import (
        PostgresWaitingForMeActiveRepository,
    )

    return PostgresWaitingForMeActiveRepository(session_factory)


# --- user helper ------------------------------------------------------------


async def insert_user(session_factory, phone: str = "+972546610653") -> str:
    """Insert a user row and return its id (UUID string)."""
    from sqlalchemy import text

    async with session_factory() as session:
        result = await session.execute(
            text("INSERT INTO users (phone_number) VALUES (:p) RETURNING id"),
            {"p": phone},
        )
        user_id = str(result.scalar_one())
        await session.commit()
    return user_id


async def insert_result(
    session_factory,
    user_id: str,
    chat_id: str = "972508765432@c.us",
    target_version: int = 1,
) -> str:
    """Insert a waiting_for_me_results row and return its id (UUID string)."""
    from sqlalchemy import text

    async with session_factory() as session:
        result = await session.execute(
            text(
                "INSERT INTO waiting_for_me_results "
                "(user_id, chat_id, target_version, decision) "
                "VALUES (:u, :c, :v, 'waiting_for_me') RETURNING id"
            ),
            {"u": user_id, "c": chat_id, "v": target_version},
        )
        result_id = str(result.scalar_one())
        await session.commit()
    return result_id
