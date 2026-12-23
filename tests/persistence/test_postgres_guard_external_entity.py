"""External-entity (E) registry — real PostgreSQL integration tests.

Covers the Phase 2B durable E-registry on a migrated testcontainer
database: migration up/down with its constraints, versioned state and
compare-and-swap commits (stale refusal, no-op idempotence), conflict
prevention (alias reassignment, scope ownership), restart/worker
migration stability, caller-managed transactions with rollback and
retry, privacy (only fingerprints and labels ever persisted), the
monitored-child deletion cascade, and the key-verification guard
(refusal when the record is missing while mappings exist — the Phase
2A gap closed in Phase 2B; refusal under a changed secret).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import uuid
from dataclasses import replace
from pathlib import Path

import pytest
from guardmyteen_ai.pseudonymization import _normalized
from sqlalchemy import create_engine, text
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
)

from echo_v2.persistence.postgres_guard_external_entity import (
    PostgresGuardExternalEntityRepository,
)
from echo_v2.services.guard_external_entity_registry import (
    GuardExternalEntityConflictError,
    GuardExternalEntityStaging,
    GuardExternalEntityStaleStateError,
    GuardExternalEntityState,
    GuardExternalEntityStateError,
    empty_external_entity_state,
    external_entity_scope_fingerprint,
    staged_external_entity_state,
)
from echo_v2.services.guard_identity_registry import (
    GuardIdentitySecretMismatchError,
    GuardIdentityVerificationMissingError,
    parse_guard_identity_hmac_secret,
)

pytestmark = pytest.mark.asyncio

_REPO_ROOT = Path(__file__).resolve().parents[2]

SECRET = parse_guard_identity_hmac_secret("5f" * 32)
ROTATED_SECRET = parse_guard_identity_hmac_secret("6e" * 32)


def _key_fingerprint(secret: bytes = SECRET) -> str:
    from echo_v2.services.guard_identity_registry import (
        key_verification_fingerprint,
    )

    return key_verification_fingerprint(secret)


RUNTIME_VERSION = "identity-pseudonymization-v3"

SCOPE = "scope-e2e-external-entity"
OTHER_SCOPE = "scope-other-chat"


def _alias_fingerprint(scope: str, name: str) -> str:
    """The pinned runtime's alias fingerprint, computed independently
    (an HMAC of the canonical [scope, kind, normalized name])."""
    return hmac.new(
        SECRET,
        json.dumps(
            [scope, "entity", _normalized(name)],
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode(),
        hashlib.sha256,
    ).hexdigest()


def _entity_aliases(scope: str, *names: str) -> dict[str, str]:
    """Alias fingerprints mapped to consecutive E labels (as a staged
    plan would allocate them)."""
    return {
        _alias_fingerprint(scope, name): f"E{index}"
        for index, name in enumerate(names, start=1)
    }


def _staging(
    state: GuardExternalEntityState,
    entities: dict[str, str],
    next_entity_number: int,
) -> GuardExternalEntityStaging:
    """A staging exactly as the pseudonymization service produces it:
    the pinned runtime's staged snapshot converted against the
    loaded state."""
    from guardmyteen_ai.identity_pseudonymizer import ChatIdentityRegistry

    snapshot = dict(ChatIdentityRegistry(key=SECRET, scope=state.scope).snapshot())
    snapshot["entities"] = entities
    snapshot["next_e"] = next_entity_number
    return staged_external_entity_state(state, snapshot)


def _repo(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    secret: bytes = SECRET,
) -> PostgresGuardExternalEntityRepository:
    return PostgresGuardExternalEntityRepository(session_factory, hmac_secret=secret)


async def _insert_user(session_factory: async_sessionmaker[AsyncSession]) -> str:
    user_id = uuid.uuid4()
    async with session_factory() as session:
        await session.execute(
            text("INSERT INTO users (id, phone_number) VALUES (:id, :p)"),
            {"id": user_id, "p": f"+97250{user_id.int % 10_000_000:07d}"},
        )
        await session.commit()
    return str(user_id)


# --------------------------------------------------------------------------
# Migration
# --------------------------------------------------------------------------


async def test_migration_0091_up_and_down(postgres_url) -> None:
    """The E-registry tables migrate both ways with their constraints."""
    from alembic import command
    from alembic.config import Config

    from echo_v2.persistence.db import _sync_url

    scratch = f"echo_migration_{uuid.uuid4().hex[:12]}"
    server_url = postgres_url.rsplit("/", 1)[0] + "/test"
    admin = create_engine(server_url, isolation_level="AUTOCOMMIT")
    try:
        with admin.connect() as conn:
            conn.exec_driver_sql(f'DROP DATABASE IF EXISTS "{scratch}"')
            conn.exec_driver_sql(f'CREATE DATABASE "{scratch}"')
        sync_url = _sync_url(postgres_url.rsplit("/", 1)[0] + "/" + scratch)
        ini = _REPO_ROOT / "src" / "echo_v2" / "persistence" / "alembic" / "alembic.ini"

        def _run(fn, revision: str) -> None:
            import os

            cfg = Config(str(ini))
            cfg.set_main_option("sqlalchemy.url", sync_url)
            saved = os.environ.get("DATABASE_URL")
            os.environ["DATABASE_URL"] = ""
            try:
                fn(cfg, revision)
            finally:
                if saved is not None:
                    os.environ["DATABASE_URL"] = saved
                else:
                    os.environ.pop("DATABASE_URL", None)

        _run(command.upgrade, "0090_guard_identity_key_checks")
        engine = create_engine(sync_url)
        with engine.begin() as conn:
            assert (
                conn.exec_driver_sql(
                    "SELECT to_regclass('guard_external_entities')"
                ).scalar()
                is None
            )
        _run(command.upgrade, "0091_guard_external_entities")
        with engine.begin() as conn:
            assert (
                conn.exec_driver_sql(
                    "SELECT to_regclass('guard_external_entities')"
                ).scalar()
                is not None
            )
            assert (
                conn.exec_driver_sql(
                    "SELECT to_regclass('guard_external_entity_states')"
                ).scalar()
                is not None
            )
            constraints = {
                row[0]
                for row in conn.exec_driver_sql(
                    "SELECT conname FROM pg_constraint "
                    "WHERE conrelid = 'guard_external_entities'::regclass"
                )
            }
            assert {
                "guard_external_entities_pkey",
                "guard_external_entities_scope_alias_key",
                "guard_external_entities_label_check",
                "guard_external_entities_fingerprint_check",
            } <= constraints
            state_constraints = {
                row[0]
                for row in conn.exec_driver_sql(
                    "SELECT conname FROM pg_constraint "
                    "WHERE conrelid = 'guard_external_entity_states'::regclass"
                )
            }
            assert {
                "guard_external_entity_states_pkey",
                "guard_external_entity_states_version_check",
                "guard_external_entity_states_counter_check",
            } <= state_constraints
            user_id = conn.exec_driver_sql(
                "INSERT INTO users (phone_number) VALUES ('+972500000009') RETURNING id"
            ).scalar()
        # The label CHECK enforces the E identifier contract (a failed
        # CHECK aborts the enclosing transaction — own transaction).
        with (
            pytest.raises(Exception, match="label_check"),
            engine.begin() as conn,
        ):
            conn.exec_driver_sql(
                "INSERT INTO guard_external_entities "
                "(monitored_child_id, scope_hash, alias_hash, entity_label) "
                f"VALUES ('{user_id}', repeat('a', 64), repeat('b', 64), 'e1')"
            )
        # The alias-fingerprint CHECK requires 64-hex digests.
        with (
            pytest.raises(Exception, match="fingerprint_check"),
            engine.begin() as conn,
        ):
            conn.exec_driver_sql(
                "INSERT INTO guard_external_entities "
                "(monitored_child_id, scope_hash, alias_hash, entity_label) "
                f"VALUES ('{user_id}', repeat('a', 64), 'not-hex', 'E1')"
            )
        _run(command.downgrade, "0090_guard_identity_key_checks")
        with engine.begin() as conn:
            assert (
                conn.exec_driver_sql(
                    "SELECT to_regclass('guard_external_entities')"
                ).scalar()
                is None
            )
            assert (
                conn.exec_driver_sql(
                    "SELECT to_regclass('guard_external_entity_states')"
                ).scalar()
                is None
            )
        engine.dispose()
    finally:
        cleanup = create_engine(server_url, isolation_level="AUTOCOMMIT")
        with cleanup.connect() as conn:
            conn.exec_driver_sql(f'DROP DATABASE IF EXISTS "{scratch}"')
        cleanup.dispose()


# --------------------------------------------------------------------------
# Load / commit semantics
# --------------------------------------------------------------------------


async def test_empty_scope_loads_empty_state_without_writing(
    session_factory, clean_db
) -> None:
    child = await _insert_user(session_factory)
    state = await _repo(session_factory).load_state(
        monitored_child_id=child, scope=SCOPE
    )
    assert state == empty_external_entity_state(
        SCOPE, key_fingerprint=_key_fingerprint()
    )
    async with session_factory() as session:
        rows = await session.execute(text("SELECT * FROM guard_external_entities"))
        assert rows.fetchall() == []
        states = await session.execute(
            text("SELECT * FROM guard_external_entity_states")
        )
        assert states.fetchall() == []


async def test_commit_and_reload_preserves_entities_across_restarts(
    session_factory, clean_db
) -> None:
    """External people appearing in multiple batches keep their E
    labels across repo instances (restart / worker migration) and
    days — no rotation."""
    child = await _insert_user(session_factory)
    repo = _repo(session_factory)
    state = await repo.load_state(monitored_child_id=child, scope=SCOPE)
    staging = _staging(state, _entity_aliases(SCOPE, "דני", "רוני"), 3)
    assert await repo.commit_staged(monitored_child_id=child, staging=staging) == 1
    # A NEW repository instance (a restarted worker / another process).
    reloaded = await _repo(session_factory).load_state(
        monitored_child_id=child, scope=SCOPE
    )
    assert reloaded.version == 1
    assert reloaded.next_entity_number == 3
    assert set(reloaded.alias_hashes.values()) == {"E1", "E2"}
    assert reloaded.runtime_version == RUNTIME_VERSION


async def test_concurrent_stagings_refuse_stale_versions(
    session_factory, clean_db
) -> None:
    """Two batches staging from the same base version: the second
    commit is refused as stale — nothing merged, nothing written."""
    child = await _insert_user(session_factory)
    repo = _repo(session_factory)
    state = await repo.load_state(monitored_child_id=child, scope=SCOPE)
    first = _staging(state, _entity_aliases(SCOPE, "דני"), 2)
    second = _staging(state, _entity_aliases(SCOPE, "רונית"), 2)
    assert await repo.commit_staged(monitored_child_id=child, staging=first) == 1
    with pytest.raises(GuardExternalEntityStaleStateError):
        await repo.commit_staged(monitored_child_id=child, staging=second)
    reloaded = await repo.load_state(monitored_child_id=child, scope=SCOPE)
    assert reloaded.version == 1
    # Only the first batch's entity exists — the stale one wrote nothing.
    assert set(reloaded.alias_hashes.values()) == {"E1"}


async def test_noop_commit_does_not_bump_the_version(session_factory, clean_db) -> None:
    child = await _insert_user(session_factory)
    repo = _repo(session_factory)
    state = await repo.load_state(monitored_child_id=child, scope=SCOPE)
    staging = _staging(state, _entity_aliases(SCOPE, "דני"), 2)
    assert await repo.commit_staged(monitored_child_id=child, staging=staging) == 1
    # An identical no-op staging built on the CURRENT version commits
    # nothing and does not bump the version (a no-op commit must not
    # invalidate other in-flight stagings).
    current = await repo.load_state(monitored_child_id=child, scope=SCOPE)
    noop = _staging(current, dict(current.alias_hashes), current.next_entity_number)
    assert await repo.commit_staged(monitored_child_id=child, staging=noop) == 1
    assert (await repo.load_state(monitored_child_id=child, scope=SCOPE)).version == 1


async def test_conflicting_alias_reassignment_is_refused(
    session_factory, clean_db
) -> None:
    """An alias fingerprint never moves to a different label (the
    repository's own defense — a rogue staging is still refused)."""
    child = await _insert_user(session_factory)
    repo = _repo(session_factory)
    state = await repo.load_state(monitored_child_id=child, scope=SCOPE)
    await repo.commit_staged(
        monitored_child_id=child,
        staging=_staging(state, _entity_aliases(SCOPE, "דני"), 2),
    )
    current = await repo.load_state(monitored_child_id=child, scope=SCOPE)
    alias = _alias_fingerprint(SCOPE, "דני")
    conflicting = GuardExternalEntityStaging(
        scope=SCOPE,
        base_version=current.version,
        runtime_version=RUNTIME_VERSION,
        alias_hashes={alias: "E9"},
        next_entity_number=10,
        key_fingerprint=_key_fingerprint(),
    )
    with pytest.raises(GuardExternalEntityConflictError):
        await repo.commit_staged(monitored_child_id=child, staging=conflicting)
    # Nothing was written: the alias still maps to its original label.
    reloaded = await repo.load_state(monitored_child_id=child, scope=SCOPE)
    assert reloaded.alias_hashes[alias] == "E1"


async def test_scope_ownership_is_enforced(session_factory, clean_db) -> None:
    child = await _insert_user(session_factory)
    other_child = await _insert_user(session_factory)
    repo = _repo(session_factory)
    state = await repo.load_state(monitored_child_id=child, scope=SCOPE)
    await repo.commit_staged(
        monitored_child_id=child,
        staging=_staging(state, _entity_aliases(SCOPE, "דני"), 2),
    )
    # Another child cannot load or commit the same scope.
    with pytest.raises(GuardExternalEntityConflictError):
        await repo.load_state(monitored_child_id=other_child, scope=SCOPE)
    with pytest.raises(GuardExternalEntityConflictError):
        await repo.commit_staged(
            monitored_child_id=other_child,
            staging=GuardExternalEntityStaging(
                scope=SCOPE,
                base_version=1,
                runtime_version=RUNTIME_VERSION,
                alias_hashes={},
                next_entity_number=2,
                key_fingerprint=_key_fingerprint(),
            ),
        )


async def test_scopes_are_isolated(session_factory, clean_db) -> None:
    child = await _insert_user(session_factory)
    repo = _repo(session_factory)
    first_state = await repo.load_state(monitored_child_id=child, scope=SCOPE)
    await repo.commit_staged(
        monitored_child_id=child,
        staging=_staging(first_state, _entity_aliases(SCOPE, "דני"), 2),
    )
    other_state = await repo.load_state(monitored_child_id=child, scope=OTHER_SCOPE)
    await repo.commit_staged(
        monitored_child_id=child,
        staging=_staging(other_state, _entity_aliases(OTHER_SCOPE, "דני"), 2),
    )
    reloaded_other = await repo.load_state(monitored_child_id=child, scope=OTHER_SCOPE)
    # Different scopes allocate independently (the same name may be a
    # different person — never merged across scopes).
    assert set(reloaded_other.alias_hashes.values()) == {"E1"}
    assert (
        reloaded_other.alias_hashes
        != (await repo.load_state(monitored_child_id=child, scope=SCOPE)).alias_hashes
    )


async def test_caller_managed_transaction_rollback_and_retry(
    session_factory, clean_db
) -> None:
    """A rolled-back commit never happened (Phase 2C: the same
    transaction carries the transformed messages); the retry commits
    cleanly against the unchanged version."""
    child = await _insert_user(session_factory)
    repo = _repo(session_factory)
    state = await repo.load_state(monitored_child_id=child, scope=SCOPE)
    staging = _staging(state, _entity_aliases(SCOPE, "דני"), 2)
    async with session_factory() as session:
        await repo.commit_staged(
            monitored_child_id=child, staging=staging, session=session
        )
        # Simulate a failure elsewhere in the caller's transaction
        # (message persistence) — everything rolls back together.
        await session.rollback()
    reloaded = await repo.load_state(monitored_child_id=child, scope=SCOPE)
    assert reloaded == empty_external_entity_state(
        SCOPE, key_fingerprint=_key_fingerprint()
    )
    # The retry (a fresh staging on the unchanged version) commits.
    retry = _staging(reloaded, _entity_aliases(SCOPE, "דני"), 2)
    assert await repo.commit_staged(monitored_child_id=child, staging=retry) == 1
    final = await repo.load_state(monitored_child_id=child, scope=SCOPE)
    assert final.version == 1
    assert set(final.alias_hashes.values()) == {"E1"}


async def test_caller_managed_transaction_commits_atomically(
    session_factory, clean_db
) -> None:
    """The caller's commit persists the staged state — the Phase 2C
    atomic message + entity commit."""
    child = await _insert_user(session_factory)
    repo = _repo(session_factory)
    state = await repo.load_state(monitored_child_id=child, scope=SCOPE)
    staging = _staging(state, _entity_aliases(SCOPE, "דני"), 2)
    async with session_factory() as session:
        await repo.commit_staged(
            monitored_child_id=child, staging=staging, session=session
        )
        await session.commit()
    reloaded = await repo.load_state(monitored_child_id=child, scope=SCOPE)
    assert reloaded.version == 1


async def test_runtime_version_mismatch_refuses_to_commit(
    session_factory, clean_db
) -> None:
    child = await _insert_user(session_factory)
    repo = _repo(session_factory)
    state = await repo.load_state(monitored_child_id=child, scope=SCOPE)
    await repo.commit_staged(
        monitored_child_id=child,
        staging=_staging(state, _entity_aliases(SCOPE, "דני"), 2),
    )
    current = await repo.load_state(monitored_child_id=child, scope=SCOPE)
    future = replace(
        _staging(current, dict(current.alias_hashes), current.next_entity_number),
        runtime_version="identity-pseudonymization-v4",
    )
    with pytest.raises(GuardExternalEntityStateError):
        await repo.commit_staged(monitored_child_id=child, staging=future)


async def test_inconsistent_counter_refuses_to_commit(
    session_factory, clean_db
) -> None:
    """The repository's defensive backstop: a rogue staging whose
    counter does not exceed its labels is refused before any write."""
    child = await _insert_user(session_factory)
    repo = _repo(session_factory)
    state = await repo.load_state(monitored_child_id=child, scope=SCOPE)
    rogue = GuardExternalEntityStaging(
        scope=SCOPE,
        base_version=state.version,
        runtime_version=RUNTIME_VERSION,
        alias_hashes=_entity_aliases(SCOPE, "דני"),
        next_entity_number=1,
        key_fingerprint=_key_fingerprint(),
    )
    with pytest.raises(GuardExternalEntityStateError):
        await repo.commit_staged(monitored_child_id=child, staging=rogue)
    reloaded = await repo.load_state(monitored_child_id=child, scope=SCOPE)
    assert reloaded == empty_external_entity_state(
        SCOPE, key_fingerprint=_key_fingerprint()
    )


# --------------------------------------------------------------------------
# Key verification (Phase 2A gap closed in Phase 2B)
# --------------------------------------------------------------------------


async def test_missing_key_record_with_entity_mappings_refuses(
    session_factory, clean_db
) -> None:
    """Gap 2: the verification record may not be (re-)initialized
    while entity mappings already exist — on load AND on commit."""
    child = await _insert_user(session_factory)
    repo = _repo(session_factory)
    state = await repo.load_state(monitored_child_id=child, scope=SCOPE)
    await repo.commit_staged(
        monitored_child_id=child,
        staging=_staging(state, _entity_aliases(SCOPE, "דני"), 2),
    )
    # Simulate record loss (the verification row was dropped): every
    # further load and commit refuses loudly — never a silent
    # re-initialization under a possibly different secret.
    async with session_factory() as session:
        await session.execute(text("DELETE FROM guard_identity_key_checks"))
        await session.commit()
    with pytest.raises(GuardIdentityVerificationMissingError):
        await repo.load_state(monitored_child_id=child, scope=SCOPE)
    with pytest.raises(GuardIdentityVerificationMissingError):
        await repo.commit_staged(
            monitored_child_id=child,
            staging=GuardExternalEntityStaging(
                scope=OTHER_SCOPE,
                base_version=0,
                runtime_version=RUNTIME_VERSION,
                alias_hashes=_entity_aliases(OTHER_SCOPE, "רוני"),
                next_entity_number=2,
                key_fingerprint=_key_fingerprint(),
            ),
        )


async def test_changed_secret_refuses_load_and_commit(
    session_factory, clean_db
) -> None:
    child = await _insert_user(session_factory)
    repo = _repo(session_factory)
    state = await repo.load_state(monitored_child_id=child, scope=SCOPE)
    await repo.commit_staged(
        monitored_child_id=child,
        staging=_staging(state, _entity_aliases(SCOPE, "דני"), 2),
    )
    rotated = _repo(session_factory, secret=ROTATED_SECRET)
    with pytest.raises(GuardIdentitySecretMismatchError):
        await rotated.load_state(monitored_child_id=child, scope=SCOPE)
    # A fresh scope under the rotated secret also refuses (the pin
    # belongs to the original secret).
    fresh = empty_external_entity_state("scope-fresh")
    with pytest.raises(GuardIdentitySecretMismatchError):
        await rotated.commit_staged(
            monitored_child_id=child,
            staging=_staging(fresh, _entity_aliases("scope-fresh", "דני"), 2),
        )


async def test_first_commit_establishes_the_key_record(
    session_factory, clean_db
) -> None:
    """With no mappings anywhere, the first commit establishes the
    verification record under the current secret."""
    child = await _insert_user(session_factory)
    repo = _repo(session_factory)
    state = await repo.load_state(monitored_child_id=child, scope=SCOPE)
    await repo.commit_staged(
        monitored_child_id=child,
        staging=_staging(state, _entity_aliases(SCOPE, "דני"), 2),
    )
    async with session_factory() as session:
        count = (
            await session.execute(
                text("SELECT count(*) FROM guard_identity_key_checks WHERE id = 1")
            )
        ).scalar()
    assert count == 1


# --------------------------------------------------------------------------
# Privacy and lifecycle
# --------------------------------------------------------------------------


async def test_persistence_never_stores_original_names_or_aliases(
    session_factory, clean_db
) -> None:
    child = await _insert_user(session_factory)
    repo = _repo(session_factory)
    state = await repo.load_state(monitored_child_id=child, scope=SCOPE)
    # The raw names used to build the fingerprints — none may ever
    # appear in a persisted column, error or log line.
    await repo.commit_staged(
        monitored_child_id=child,
        staging=_staging(state, _entity_aliases(SCOPE, "דני", "רונית"), 3),
    )
    async with session_factory() as session:
        rows = (
            await session.execute(
                text(
                    "SELECT scope_hash, alias_hash, entity_label "
                    "FROM guard_external_entities"
                )
            )
        ).fetchall()
        assert len(rows) == 2
        for row in rows:
            scope_hash, alias_hash, label = row
            assert re.fullmatch(r"[0-9a-f]{64}", scope_hash)
            assert re.fullmatch(r"[0-9a-f]{64}", alias_hash)
            assert re.fullmatch(r"E[1-9][0-9]*", label)
        state_row = (
            await session.execute(
                text(
                    "SELECT version, next_entity_number, runtime_version "
                    "FROM guard_external_entity_states"
                )
            )
        ).fetchone()
        assert state_row is not None
        assert state_row[2] == RUNTIME_VERSION
        # The scope fingerprint is the domain-separated HMAC of the
        # opaque scope — never the scope itself.
        expected_scope = external_entity_scope_fingerprint(SECRET, SCOPE)
        assert {row[0] for row in rows} == {expected_scope}
        for row in rows:
            for column in row:
                assert "דני" not in str(column)
                assert "רונית" not in str(column)
                assert SCOPE not in str(column)


async def test_rows_cascade_with_monitored_child_deletion(
    session_factory, clean_db
) -> None:
    child = await _insert_user(session_factory)
    repo = _repo(session_factory)
    state = await repo.load_state(monitored_child_id=child, scope=SCOPE)
    await repo.commit_staged(
        monitored_child_id=child,
        staging=_staging(state, _entity_aliases(SCOPE, "דני"), 2),
    )
    async with session_factory() as session:
        await session.execute(text("DELETE FROM users WHERE id = :id"), {"id": child})
        await session.commit()
    async with session_factory() as session:
        remaining = (
            await session.execute(text("SELECT count(*) FROM guard_external_entities"))
        ).scalar()
        states = (
            await session.execute(
                text("SELECT count(*) FROM guard_external_entity_states")
            )
        ).scalar()
    assert remaining == 0
    assert states == 0


# --------------------------------------------------------------------------
# Finding 2 — append-only / monotone-counter integrity regressions
# --------------------------------------------------------------------------


async def test_staged_snapshot_omitting_an_existing_mapping_is_refused(
    session_factory, clean_db
) -> None:
    """Strictly append-only: a staged snapshot that DROPS a currently
    durable mapping is refused — never a silent shrink."""
    child = await _insert_user(session_factory)
    repo = _repo(session_factory)
    state = await repo.load_state(monitored_child_id=child, scope=SCOPE)
    first = _staging(state, _entity_aliases(SCOPE, "דני", "רונית"), 3)
    await repo.commit_staged(monitored_child_id=child, staging=first)
    current = await repo.load_state(monitored_child_id=child, scope=SCOPE)
    assert set(current.alias_hashes.values()) == {"E1", "E2"}
    # A rogue staging that keeps only one of the two mappings and
    # LOWERS the counter — refused before any write.
    surviving = next(iter(_entity_aliases(SCOPE, "דני")))
    rogue = GuardExternalEntityStaging(
        scope=SCOPE,
        base_version=current.version,
        runtime_version=RUNTIME_VERSION,
        alias_hashes={surviving: "E1"},
        next_entity_number=2,
        key_fingerprint=_key_fingerprint(),
    )
    with pytest.raises(GuardExternalEntityStateError):
        await repo.commit_staged(monitored_child_id=child, staging=rogue)
    reloaded = await repo.load_state(monitored_child_id=child, scope=SCOPE)
    assert reloaded == current  # nothing changed


async def test_commit_lowering_the_entity_counter_is_refused(
    session_factory, clean_db
) -> None:
    """E identifiers are never recycled: a staging whose counter
    moves backwards is refused even when its mappings are a superset."""
    child = await _insert_user(session_factory)
    repo = _repo(session_factory)
    state = await repo.load_state(monitored_child_id=child, scope=SCOPE)
    first = _staging(state, _entity_aliases(SCOPE, "דני", "רונית"), 3)
    await repo.commit_staged(monitored_child_id=child, staging=first)
    current = await repo.load_state(monitored_child_id=child, scope=SCOPE)
    lowered = GuardExternalEntityStaging(
        scope=SCOPE,
        base_version=current.version,
        runtime_version=RUNTIME_VERSION,
        alias_hashes={
            **current.alias_hashes,
            _alias_fingerprint(SCOPE, "טל"): "E3",
        },
        next_entity_number=2,  # below the durable counter (3)
        key_fingerprint=_key_fingerprint(),
    )
    with pytest.raises(GuardExternalEntityStateError):
        await repo.commit_staged(monitored_child_id=child, staging=lowered)
    reloaded = await repo.load_state(monitored_child_id=child, scope=SCOPE)
    assert reloaded.next_entity_number == 3


async def test_service_level_staging_rejects_incomplete_snapshots() -> None:
    """The staging conversion itself (what the service produces from
    the pinned runtime's snapshot) refuses a snapshot that omits an
    existing mapping or lowers the counter — before any repository
    call."""
    state = GuardExternalEntityState(
        scope=SCOPE,
        version=2,
        runtime_version=RUNTIME_VERSION,
        alias_hashes=_entity_aliases(SCOPE, "דני", "רונית"),
        next_entity_number=3,
    )
    from guardmyteen_ai.identity_pseudonymizer import ChatIdentityRegistry

    base = dict(ChatIdentityRegistry(key=SECRET, scope=SCOPE).snapshot())
    # Omit one mapping: append-only violation.
    shrunken = dict(base)
    shrunken["entities"] = _entity_aliases(SCOPE, "דני")
    shrunken["next_e"] = 3
    with pytest.raises(GuardExternalEntityStateError):
        staged_external_entity_state(state, shrunken)
    # Lower the counter: identifier recycling.
    lowered = dict(base)
    lowered["entities"] = {
        **_entity_aliases(SCOPE, "דני"),
        **_entity_aliases(SCOPE, "רונית"),
    }
    lowered["next_e"] = 2
    with pytest.raises(GuardExternalEntityStateError):
        staged_external_entity_state(state, lowered)


async def test_concurrent_commits_never_recycle_identifiers(
    session_factory, clean_db
) -> None:
    """Two concurrent stagings from the same base: the loser is
    refused as stale, and the durable counter only ever moves forward
    — the winner's label numbering continues monotonically after the
    refused attempt."""
    child = await _insert_user(session_factory)
    repo = _repo(session_factory)
    state = await repo.load_state(monitored_child_id=child, scope=SCOPE)
    first = _staging(state, _entity_aliases(SCOPE, "דני"), 2)
    second = _staging(state, _entity_aliases(SCOPE, "רונית"), 2)
    assert await repo.commit_staged(monitored_child_id=child, staging=first) == 1
    with pytest.raises(GuardExternalEntityStaleStateError):
        await repo.commit_staged(monitored_child_id=child, staging=second)
    # The next legitimate batch continues from the durable counter.
    current = await repo.load_state(monitored_child_id=child, scope=SCOPE)
    nxt = _staging(
        current,
        {**current.alias_hashes, _alias_fingerprint(SCOPE, "רונית"): "E2"},
        3,
    )
    assert await repo.commit_staged(monitored_child_id=child, staging=nxt) == 2
    final = await repo.load_state(monitored_child_id=child, scope=SCOPE)
    assert set(final.alias_hashes.values()) == {"E1", "E2"}
    assert final.next_entity_number == 3


async def test_caller_managed_rollback_preserves_append_only_state(
    session_factory, clean_db
) -> None:
    """A caller-managed transaction that rolls back after the insert
    leaves the durable state untouched — the retry appends (never
    replaces) the same mappings."""
    child = await _insert_user(session_factory)
    repo = _repo(session_factory)
    state = await repo.load_state(monitored_child_id=child, scope=SCOPE)
    staging = _staging(state, _entity_aliases(SCOPE, "דני"), 2)
    async with session_factory() as session:
        await repo.commit_staged(
            monitored_child_id=child, staging=staging, session=session
        )
        await session.rollback()
    reloaded = await repo.load_state(monitored_child_id=child, scope=SCOPE)
    assert reloaded == empty_external_entity_state(
        SCOPE, key_fingerprint=_key_fingerprint()
    )
    retry = _staging(reloaded, _entity_aliases(SCOPE, "דני"), 2)
    async with session_factory() as session:
        await repo.commit_staged(
            monitored_child_id=child, staging=retry, session=session
        )
        await session.commit()
    final = await repo.load_state(monitored_child_id=child, scope=SCOPE)
    assert set(final.alias_hashes.values()) == {"E1"}
    assert final.next_entity_number == 2


# ---------------------------------------------------------------------------
# HMAC key-fingerprint binding (service ↔ repository consistency)
# ---------------------------------------------------------------------------


async def test_loaded_state_carries_the_verified_key_fingerprint(
    session_factory, clean_db
) -> None:
    """Every load (empty or populated) stamps the repository's verified
    key fingerprint, binding the state to the key material its
    fingerprints were computed under."""
    child = await _insert_user(session_factory)
    repo = _repo(session_factory)
    empty = await repo.load_state(monitored_child_id=child, scope=SCOPE)
    assert empty.key_fingerprint == _key_fingerprint()
    staging = _staging(empty, _entity_aliases(SCOPE, "דני"), 2)
    await repo.commit_staged(monitored_child_id=child, staging=staging)
    loaded = await repo.load_state(monitored_child_id=child, scope=SCOPE)
    assert loaded.key_fingerprint == _key_fingerprint()
    assert loaded.alias_hashes


async def test_repository_refuses_a_staging_bound_to_a_different_key(
    session_factory, clean_db
) -> None:
    """A staging whose key binding does not match the repository's
    verified secret is refused BEFORE any lock or write (the service
    and the repository can never disagree on the HMAC secret)."""
    child = await _insert_user(session_factory)
    repo = _repo(session_factory)
    state = await repo.load_state(monitored_child_id=child, scope=SCOPE)
    foreign_staging = GuardExternalEntityStaging(
        scope=SCOPE,
        base_version=state.version,
        runtime_version=RUNTIME_VERSION,
        alias_hashes=_entity_aliases(SCOPE, "דני"),
        next_entity_number=2,
        key_fingerprint=_key_fingerprint(ROTATED_SECRET),
    )
    with pytest.raises(GuardIdentitySecretMismatchError):
        await repo.commit_staged(monitored_child_id=child, staging=foreign_staging)
    # Nothing was written.
    reloaded = await repo.load_state(monitored_child_id=child, scope=SCOPE)
    assert reloaded == empty_external_entity_state(
        SCOPE, key_fingerprint=_key_fingerprint()
    )


async def test_service_refuses_state_loaded_by_a_mismatched_repository(
    session_factory, clean_db
) -> None:
    """End-to-end mismatch: a state loaded by a repository keyed with
    secret B, handed to a service configured with secret A, is refused
    BEFORE any model call — never a divergent E allocation."""
    from dataclasses import dataclass
    from typing import Any

    from echo_v2.services.guard_pseudonymization import (
        GuardPseudonymizationService,
    )

    child = await _insert_user(session_factory)
    # First establish durable mappings under the SERVICE's secret.
    good_repo = _repo(session_factory)
    state = await good_repo.load_state(monitored_child_id=child, scope=SCOPE)
    staging = _staging(state, _entity_aliases(SCOPE, "דני"), 2)
    await good_repo.commit_staged(monitored_child_id=child, staging=staging)

    # A MISCONFIGURED worker loads the same scope with a different
    # secret: the pinned key-verification row refuses the load outright
    # (the hard failure), so simulate the divergent state directly —
    # the repository-stamped binding of a foreign key.
    foreign_repo = _repo(session_factory, secret=ROTATED_SECRET)
    with pytest.raises(GuardIdentitySecretMismatchError):
        await foreign_repo.load_state(monitored_child_id=child, scope=SCOPE)

    # The service-side guard: any state bound to a foreign fingerprint
    # is rejected before the model, with zero provider calls.
    @dataclass(frozen=True)
    class _Completion:
        decision: Any
        model: str
        input_tokens: int
        output_tokens: int

    class CountingProvider:
        calls = 0

        async def complete_structured(self, **kwargs: Any) -> Any:
            CountingProvider.calls += 1
            raise AssertionError("the model must never be invoked")

    foreign_state = await _repo(session_factory).load_state(
        monitored_child_id=child, scope=SCOPE
    )
    foreign_bound = GuardExternalEntityState(
        scope=SCOPE,
        version=foreign_state.version,
        runtime_version=RUNTIME_VERSION,
        alias_hashes=dict(foreign_state.alias_hashes),
        next_entity_number=foreign_state.next_entity_number,
        key_fingerprint=_key_fingerprint(ROTATED_SECRET),
    )
    service = GuardPseudonymizationService(
        CountingProvider(), model="mismatch-model", hmac_secret=SECRET
    )
    from echo_v2.services.guard_pseudonymization import (
        MONITORED_CHILD_SENDER,
        GuardPseudonymizationMessage,
        GuardPseudonymizationRequest,
    )

    request = GuardPseudonymizationRequest(
        monitored_child_name="מיקה",
        chat_type="group",
        scope=SCOPE,
        new_messages=(
            GuardPseudonymizationMessage(message_id="w1", sender="P1", text="דני בא"),
        ),
        external_entity_state=foreign_bound,
    )
    assert MONITORED_CHILD_SENDER  # imported contract marker
    result = await service.pseudonymize(request)
    assert result.status == "unresolved"
    assert result.failure_code == "registry_key_mismatch"
    assert result.messages is None
    assert CountingProvider.calls == 0


async def test_matching_key_binding_flows_end_to_end(session_factory, clean_db) -> None:
    """The positive path: repo-loaded state (stamped) + same-secret
    service → ready, staged state carries the binding, commit accepts."""
    from echo_v2.services.guard_pseudonymization import (
        GuardPseudonymizationMessage,
        GuardPseudonymizationRequest,
        GuardPseudonymizationService,
    )
    from tests.services.test_guard_pseudonymization_service import (
        MODEL,
        ScriptedPlansProvider,
        _mention,
        _plan,
    )

    child = await _insert_user(session_factory)
    repo = _repo(session_factory)
    state = await repo.load_state(monitored_child_id=child, scope=SCOPE)
    provider = ScriptedPlansProvider()
    provider.script(_plan(_mention("M1", "דני", 1, "other_person", "E1")))
    service = GuardPseudonymizationService(provider, model=MODEL, hmac_secret=SECRET)
    result = await service.pseudonymize(
        GuardPseudonymizationRequest(
            monitored_child_name="מיקה",
            chat_type="group",
            scope=SCOPE,
            new_messages=(
                GuardPseudonymizationMessage(
                    message_id="w1", sender="P1", text="דני בא"
                ),
            ),
            external_entity_state=state,
        )
    )
    assert result.status == "ready"
    assert result.staged_entity_state is not None
    assert result.staged_entity_state.key_fingerprint == _key_fingerprint()
    version = await repo.commit_staged(
        monitored_child_id=child, staging=result.staged_entity_state
    )
    assert version == 1
