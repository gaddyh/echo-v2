"""Migration URL precedence and local-database fail-closed tests.

Phase 2D finding F2 regression coverage: an explicitly supplied
database URL (testcontainer / scratch database) must ALWAYS win over a
``DATABASE_URL`` environment variable — a production URL in the
environment can never silently redirect a programmatic migration — and
the evaluation/replay/load-test host guard must refuse non-local
databases unless explicitly overridden.
"""

from __future__ import annotations

import pytest

from echo_v2.persistence.db import assert_local_database, run_migrations


def test_local_database_guard_accepts_localhost() -> None:
    for url in (
        "postgresql+psycopg://echo:echo@localhost:5432/echo",
        "postgresql+psycopg://echo:echo@127.0.0.1:5433/echo",
        "postgresql://echo:echo@[::1]:5432/echo",
    ):
        assert_local_database(url)


def test_local_database_guard_refuses_remote_hosts() -> None:
    for url in (
        "postgresql://echo:echo@dpg-example.render.com/tami_one_postgre",
        "postgresql://echo:echo@db.internal.prod:5432/echo",
        "mysql://user:pass@example.com/db",
    ):
        with pytest.raises(ValueError, match="non-local database host"):
            assert_local_database(url)


def test_local_database_guard_explicit_remote_override() -> None:
    assert_local_database(
        "postgresql://echo:echo@dpg-example.render.com/db", allow_remote=True
    )


async def test_run_migrations_ignores_conflicting_database_url_env(
    postgres_url: str,
) -> None:
    """The Phase 2D near-miss, pinned: a production-shaped
    ``DATABASE_URL`` in the environment must NOT redirect a migration
    pointed at the explicitly supplied (testcontainer) URL. Before the
    fix, env.py overrode the config URL whenever the variable existed;
    with the fix, the programmatic URL (``config.attributes``) wins
    and the migration succeeds against the passed database."""
    import os

    saved = os.environ.get("DATABASE_URL")
    # A sentinel that would fail loudly if it were ever contacted.
    os.environ["DATABASE_URL"] = "postgresql://sentinel:invalid@nonexistent.invalid/db"
    try:
        # Succeeds only if the passed URL wins: the sentinel host cannot
        # be reached (and would fail DNS resolution, not permissions).
        run_migrations(postgres_url.replace("+psycopg", ""))
    finally:
        if saved is not None:
            os.environ["DATABASE_URL"] = saved
        else:
            os.environ.pop("DATABASE_URL", None)
    # The migration actually applied to the TESTCONTAINER database (the
    # passed URL): its schema exists there.
    from sqlalchemy import create_engine, text

    engine = create_engine(postgres_url)
    try:
        with engine.connect() as connection:
            version = connection.execute(
                text("SELECT version_num FROM alembic_version")
            ).scalar_one()
        assert version
    finally:
        engine.dispose()
