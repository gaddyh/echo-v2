"""Participant identity registry — real PostgreSQL integration tests.

Covers the full Phase 2A registry on a migrated testcontainer
database: label allocation semantics (P1/P2/order, idempotency,
scope isolation per child and per chat, restart/worker-migration
stability, time independence, exhaustion), concurrency safety
(advisory-lock serialization across concurrent sessions — same
participant, different participants, transaction rollback and
retry, batch idempotency), privacy (no original identities in any
persisted column), and the monitored-child deletion cascade.
"""

from __future__ import annotations

import asyncio
import uuid
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from echo_v2.persistence.postgres_guard_identity import (
    MAX_PARTICIPANT_LABEL,
    PostgresGuardParticipantIdentityRepository,
)
from echo_v2.services.guard_identity_registry import (
    GuardIdentityExhaustionError,
    GuardIdentityResolutionError,
    GuardIdentitySecretError,
    GuardIdentitySecretMismatchError,
    GuardIdentityVerificationMissingError,
    GuardParticipantIdentityRegistry,
    key_verification_fingerprint,
    parse_guard_identity_hmac_secret,
    participant_fingerprint,
    runtime_alias_hash,
    scope_fingerprint,
)

pytestmark = pytest.mark.asyncio

SECRET = parse_guard_identity_hmac_secret("5f" * 32)
ROTATED_SECRET = parse_guard_identity_hmac_secret("6e" * 32)

_REV_0088 = "0088_cognitive_candidates"
_REV_0089 = "0089_guard_identity_registry"
_REV_0090 = "0090_guard_identity_key_checks"

GROUP_CHAT = "169776148148341@g.us"
OTHER_GROUP_CHAT = "987654321098@g.us"

# Raw identities used across the tests — none may ever appear in a
# persisted registry column, a log line or an error message.
RAW_PHONE = "972501234567"
RAW_JID = f"{RAW_PHONE}@s.whatsapp.net"
RAW_JID_DEVICE = f"{RAW_PHONE}:70@s.whatsapp.net"
RAW_CUS = f"{RAW_PHONE}@c.us"
RAW_LID = "9876543210@lid"
RAW_LID_DEVICE = "9876543210:0@lid"
OTHER_PHONE_JID = "972509998887@s.whatsapp.net"


async def _insert_user(session_factory, phone: str) -> str:
    user_id = uuid.uuid4()
    async with session_factory() as session:
        await session.execute(
            text("INSERT INTO users (id, phone_number) VALUES (:id, :p)"),
            {"id": user_id, "p": phone},
        )
        await session.commit()
    return str(user_id)


def _registry(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    secret: bytes = SECRET,
) -> GuardParticipantIdentityRegistry:
    return GuardParticipantIdentityRegistry(
        PostgresGuardParticipantIdentityRepository(session_factory),
        hmac_secret=secret,
    )


async def _seed_key_check(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    secret: bytes = SECRET,
) -> None:
    """Pin the key-verification row directly — fixtures that seed
    mappings via raw SQL bypass the allocation path, so they must
    establish the pin the way a prior normal allocation would have
    (otherwise the missing-record guard correctly refuses)."""
    async with session_factory() as session:
        await session.execute(
            text(
                "INSERT INTO guard_identity_key_checks (id, key_fingerprint) "
                "VALUES (1, :fingerprint) ON CONFLICT (id) DO NOTHING"
            ),
            {"fingerprint": key_verification_fingerprint(secret)},
        )
        await session.commit()


# --------------------------------------------------------------------------
# Migration
# --------------------------------------------------------------------------


async def test_migration_0089_up_and_down(postgres_url) -> None:
    """The registry table migrates both ways with its constraints."""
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
    finally:
        admin.dispose()
    sync_url = _sync_url(postgres_url.rsplit("/", 1)[0] + "/" + scratch)
    ini = (
        Path(__file__).resolve().parents[2]
        / "src"
        / "echo_v2"
        / "persistence"
        / "alembic"
        / "alembic.ini"
    )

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

    try:
        _run(command.upgrade, _REV_0088)
        engine = create_engine(sync_url)
        with engine.begin() as conn:
            assert (
                conn.exec_driver_sql(
                    "SELECT to_regclass('guard_participant_identities')"
                ).scalar()
                is None
            )
        _run(command.upgrade, _REV_0089)
        with engine.begin() as conn:
            assert (
                conn.exec_driver_sql(
                    "SELECT to_regclass('guard_participant_identities')"
                ).scalar()
                is not None
            )
            constraints = {
                row[0]
                for row in conn.exec_driver_sql(
                    "SELECT conname FROM pg_constraint "
                    "WHERE conrelid = 'guard_participant_identities'::regclass"
                )
            }
            expected = {
                "guard_participant_identities_pkey",
                "guard_participant_identities_scope_participant_key",
                "guard_participant_identities_scope_label_key",
                "guard_participant_identities_label_check",
                "guard_participant_identities_fingerprint_check",
            }
            assert expected <= constraints
            user_id = conn.exec_driver_sql(
                "INSERT INTO users (phone_number) VALUES ('+972500000001') RETURNING id"
            ).scalar()
        # The label CHECK enforces the P identifier contract (each
        # violation runs in its own transaction — a failed CHECK
        # aborts the enclosing transaction).
        with (
            pytest.raises(Exception, match="label_check"),
            engine.begin() as conn,
        ):
            conn.exec_driver_sql(
                "INSERT INTO guard_participant_identities "
                "(monitored_child_id, scope_hash, participant_hash, "
                "participant_label) VALUES ("
                f"'{user_id}', "
                "repeat('a', 64), repeat('b', 64), 'P07')"
            )
        # The fingerprint CHECK requires 64-hex digests.
        with (
            pytest.raises(Exception, match="fingerprint_check"),
            engine.begin() as conn,
        ):
            conn.exec_driver_sql(
                "INSERT INTO guard_participant_identities "
                "(monitored_child_id, scope_hash, participant_hash, "
                "participant_label) VALUES ("
                f"'{user_id}', 'not-hex', repeat('b', 64), 'P1')"
            )
        _run(command.upgrade, _REV_0090)
        with engine.begin() as conn:
            assert (
                conn.exec_driver_sql(
                    "SELECT to_regclass('guard_identity_key_checks')"
                ).scalar()
                is not None
            )
        # The singleton CHECK enforces exactly one verification row
        # (its own transaction — a failed CHECK aborts it).
        with (
            pytest.raises(Exception, match="singleton_check"),
            engine.begin() as conn,
        ):
            conn.exec_driver_sql(
                "INSERT INTO guard_identity_key_checks (id, key_fingerprint) "
                "VALUES (2, repeat('a', 64))"
            )
        _run(command.downgrade, _REV_0089)
        with engine.begin() as conn:
            assert (
                conn.exec_driver_sql(
                    "SELECT to_regclass('guard_identity_key_checks')"
                ).scalar()
                is None
            )
            assert (
                conn.exec_driver_sql(
                    "SELECT to_regclass('guard_participant_identities')"
                ).scalar()
                is not None
            )
        _run(command.downgrade, _REV_0088)
        with engine.begin() as conn:
            assert (
                conn.exec_driver_sql(
                    "SELECT to_regclass('guard_participant_identities')"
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
# Allocation semantics
# --------------------------------------------------------------------------


async def test_first_and_second_participants_receive_consecutive_labels(
    session_factory, clean_db
) -> None:
    child = await _insert_user(session_factory, "+972500000101")
    registry = _registry(session_factory)
    assert await registry.resolve_or_allocate(child, GROUP_CHAT, RAW_JID) == "P1"
    assert await registry.resolve_or_allocate(child, GROUP_CHAT, RAW_LID) == "P2"


async def test_repeated_participant_receives_the_same_label(
    session_factory, clean_db
) -> None:
    child = await _insert_user(session_factory, "+972500000102")
    registry = _registry(session_factory)
    for _ in range(5):
        assert await registry.resolve_or_allocate(child, GROUP_CHAT, RAW_JID) == "P1"


async def test_authoritative_jid_representations_share_one_label(
    session_factory, clean_db
) -> None:
    """Device suffixes and the @c.us/@s.whatsapp.net renderings of the
    same phone account are ONE authoritative identity — one label."""
    child = await _insert_user(session_factory, "+972500000103")
    registry = _registry(session_factory)
    for representation in (RAW_JID, RAW_JID_DEVICE, RAW_CUS, RAW_PHONE):
        assert (
            await registry.resolve_or_allocate(child, GROUP_CHAT, representation)
            == "P1"
        )
    assert await registry.resolve_or_allocate(child, GROUP_CHAT, RAW_LID) == "P2"
    # The LID with its own device suffix is the same LID identity.
    assert await registry.resolve_or_allocate(child, GROUP_CHAT, RAW_LID_DEVICE) == "P2"


async def test_distinct_namespaces_never_merge_participants(
    session_factory, clean_db
) -> None:
    """The same digits over the phone-JID and LID namespaces are two
    identities (no authoritative equivalence available) — two labels,
    never silently merged."""
    child = await _insert_user(session_factory, "+972500000104")
    registry = _registry(session_factory)
    assert (
        await registry.resolve_or_allocate(child, GROUP_CHAT, "123456789@lid") == "P1"
    )
    assert (
        await registry.resolve_or_allocate(
            child, GROUP_CHAT, "123456789@s.whatsapp.net"
        )
        == "P2"
    )


async def test_participants_with_identical_display_names_stay_distinct(
    session_factory, clean_db
) -> None:
    """Display names never key identity: two sender identities that a
    chat UI would render with the same name are two participants."""
    child = await _insert_user(session_factory, "+972500000105")
    registry = _registry(session_factory)
    first = await registry.resolve_or_allocate(child, GROUP_CHAT, RAW_JID)
    second = await registry.resolve_or_allocate(child, GROUP_CHAT, OTHER_PHONE_JID)
    assert first != second


async def test_display_name_changes_never_reassign_labels(
    session_factory, clean_db
) -> None:
    """The registry never sees sender names — a later 'rename' (the
    same sender identity observed with a different push name) keeps
    the participant's label."""
    child = await _insert_user(session_factory, "+972500000106")
    registry = _registry(session_factory)
    assert await registry.resolve_or_allocate(child, GROUP_CHAT, RAW_JID) == "P1"
    # Re-ingesting the same participant after a push-name change: the
    # label depends only on the sender identity.
    assert await registry.resolve_or_allocate(child, GROUP_CHAT, RAW_JID_DEVICE) == "P1"


async def test_different_chats_allocate_independent_scopes(
    session_factory, clean_db
) -> None:
    """The same participant in two chats of the same monitored child
    gets independent registry scopes (no cross-chat linkage)."""
    child = await _insert_user(session_factory, "+972500000107")
    registry = _registry(session_factory)
    assert await registry.resolve_or_allocate(child, GROUP_CHAT, RAW_JID) == "P1"
    assert await registry.resolve_or_allocate(child, OTHER_GROUP_CHAT, RAW_JID) == "P1"
    # The labels live in different scopes even when equal.
    async with session_factory() as session:
        scopes = (
            await session.execute(
                text(
                    "SELECT scope_hash, count(*) FROM "
                    "guard_participant_identities GROUP BY scope_hash"
                )
            )
        ).all()
        assert len(scopes) == 2


async def test_different_children_sharing_a_chat_allocate_independently(
    session_factory, clean_db
) -> None:
    """Two monitored children in the same group chat keep separate
    registries — the scope is (child, chat)."""
    first_child = await _insert_user(session_factory, "+972500000108")
    second_child = await _insert_user(session_factory, "+972500000109")
    registry = _registry(session_factory)
    for child in (first_child, second_child):
        assert await registry.resolve_or_allocate(child, GROUP_CHAT, RAW_JID) == "P1"
        assert await registry.resolve_or_allocate(child, GROUP_CHAT, RAW_LID) == "P2"


async def test_labels_survive_restart_worker_migration_and_session_recreation(
    postgres_url, session_factory, clean_db
) -> None:
    """Labels depend only on the persisted registry: a fresh engine
    (application restart), a fresh session factory (worker migration)
    and a recreated WAHA session (the session/connection identity is
    not part of the scope at all) all resolve the same labels."""
    child = await _insert_user(session_factory, "+972500000110")
    assert (
        await _registry(session_factory).resolve_or_allocate(child, GROUP_CHAT, RAW_JID)
        == "P1"
    )
    # A brand-new engine simulates a restarted application / a new
    # worker process pool.
    restarted_engine = create_async_engine(postgres_url, pool_pre_ping=True)
    try:
        restarted_factory = async_sessionmaker(restarted_engine, expire_on_commit=False)
        registry = _registry(restarted_factory)
        assert await registry.resolve_or_allocate(child, GROUP_CHAT, RAW_JID) == "P1"
        assert await registry.resolve_or_allocate(
            child, GROUP_CHAT, OTHER_PHONE_JID
        ) == ("P2")
        # A WAHA session recreation changes no scope input — the
        # scope is (child, chat), never a session/connection id.
        assert (
            await _registry(session_factory).resolve_or_allocate(
                child, GROUP_CHAT, RAW_JID
            )
            == "P1"
        )
    finally:
        await restarted_engine.dispose()


async def test_participants_returning_after_months_keep_their_labels(
    session_factory, clean_db
) -> None:
    """Time is not part of the mapping: a participant allocated long
    ago and re-seen after months keeps the label."""
    child = await _insert_user(session_factory, "+972500000111")
    registry = _registry(session_factory)
    await registry.resolve_or_allocate(child, GROUP_CHAT, RAW_JID)
    await registry.resolve_or_allocate(child, GROUP_CHAT, RAW_LID)
    # Backdate every allocation months into the past.
    async with session_factory() as session:
        await session.execute(
            text(
                "UPDATE guard_participant_identities "
                "SET created_at = now() - interval '400 days'"
            )
        )
        await session.commit()
    assert await registry.resolve_or_allocate(child, GROUP_CHAT, RAW_JID) == "P1"
    assert await registry.resolve_or_allocate(child, GROUP_CHAT, RAW_LID) == "P2"
    assert (
        await registry.resolve_or_allocate(child, GROUP_CHAT, OTHER_PHONE_JID) == "P3"
    )


async def test_identifier_exhaustion_is_explicit(session_factory, clean_db) -> None:
    """A scope holding P1..P9999 refuses further allocation loudly —
    labels are never recycled and never widened past the contract."""
    child = await _insert_user(session_factory, "+972500000112")
    registry = _registry(session_factory)
    await _seed_key_check(session_factory)
    scope = scope_fingerprint(
        SECRET, monitored_child_id=child, canonical_chat_id=GROUP_CHAT
    )
    known_hash = participant_fingerprint(
        SECRET, scope_hash=scope, canonical_participant_id=RAW_JID
    )
    async with session_factory() as session:
        await session.execute(
            text(
                """
                INSERT INTO guard_participant_identities (
                    monitored_child_id, scope_hash, participant_hash,
                    participant_label)
                SELECT CAST(:child AS uuid), :scope,
                       md5(g::text) || md5(('x' || g)::text), 'P' || g
                  FROM generate_series(1, :max) AS g
                ON CONFLICT DO NOTHING
                """
            ),
            {"child": child, "scope": scope, "max": MAX_PARTICIPANT_LABEL},
        )
        # Pin one digest to the known participant so P1 is verifiable.
        await session.execute(
            text(
                "DELETE FROM guard_participant_identities "
                "WHERE scope_hash = :scope AND participant_label = 'P1'"
            ),
            {"scope": scope},
        )
        await session.execute(
            text(
                """
                INSERT INTO guard_participant_identities (
                    monitored_child_id, scope_hash, participant_hash,
                    participant_label)
                VALUES (CAST(:child AS uuid), :scope, :hash, 'P1')
                """
            ),
            {"child": child, "scope": scope, "hash": known_hash},
        )
        await session.commit()
    with pytest.raises(GuardIdentityExhaustionError) as excinfo:
        await registry.resolve_or_allocate(child, GROUP_CHAT, "555000111222@lid")
    assert "never recycled" in str(excinfo.value)
    # Existing participants keep their labels at exhaustion.
    assert await registry.resolve_or_allocate(child, GROUP_CHAT, RAW_JID) == "P1"


async def test_missing_sender_identity_is_explicitly_refused(
    session_factory, clean_db
) -> None:
    child = await _insert_user(session_factory, "+972500000113")
    registry = _registry(session_factory)
    for raw in (None, "", "   "):
        with pytest.raises(GuardIdentityResolutionError) as excinfo:
            await registry.resolve_or_allocate(child, GROUP_CHAT, raw)
        if raw and raw.strip():
            assert raw not in str(excinfo.value)


async def test_invalid_secret_never_creates_an_identity_namespace(
    session_factory, clean_db
) -> None:
    child = await _insert_user(session_factory, "+972500000114")
    with pytest.raises(GuardIdentitySecretError):
        _registry(session_factory, secret=b"too-short")
    with pytest.raises(GuardIdentitySecretError):
        _registry(session_factory, secret=b"")
    # A DIFFERENT valid secret is refused by the persisted key
    # verification once the registry has allocated at all — rotation
    # is a deliberate operator procedure, never a silent new
    # namespace (see the mismatch tests below).
    assert (
        await _registry(session_factory).resolve_or_allocate(child, GROUP_CHAT, RAW_JID)
        == "P1"
    )
    with pytest.raises(GuardIdentitySecretMismatchError):
        await _registry(session_factory, secret=ROTATED_SECRET).resolve_or_allocate(
            child, GROUP_CHAT, RAW_JID
        )
    # The refusal left no partial state: the original secret still
    # works and the label is unchanged.
    assert (
        await _registry(session_factory).resolve_or_allocate(child, GROUP_CHAT, RAW_JID)
        == "P1"
    )


# --------------------------------------------------------------------------
# HMAC secret consistency (key verification)
# --------------------------------------------------------------------------


async def test_secret_change_across_restart_is_refused(
    session_factory, clean_db
) -> None:
    """The persisted key-verification fingerprint detects an
    accidental GUARD_IDENTITY_HMAC_SECRET change across restarts and
    workers: allocations under the new secret are refused BEFORE any
    read or write, with no secret or fingerprint in the error."""
    child = await _insert_user(session_factory, "+972500000130")
    await _registry(session_factory).resolve_or_allocate(child, GROUP_CHAT, RAW_JID)
    # A "restarted" registry (new instance) with a different secret is
    # refused — even for a brand-new scope whose scope hash would
    # differ under the new secret.
    with pytest.raises(GuardIdentitySecretMismatchError) as excinfo:
        await _registry(session_factory, secret=ROTATED_SECRET).resolve_or_allocate(
            child, OTHER_GROUP_CHAT, RAW_LID
        )
    message = str(excinfo.value)
    assert "GUARD_IDENTITY_HMAC_SECRET" in message
    assert "5f" * 32 not in message  # never the secret
    assert "6e" * 32 not in message
    # Nothing was allocated by the refused call.
    async with session_factory() as session:
        rows = (
            await session.execute(
                text("SELECT count(*) FROM guard_participant_identities")
            )
        ).scalar_one()
        assert rows == 1  # only the original allocation
    # The same secret keeps working after the restart.
    assert (
        await _registry(session_factory).resolve_or_allocate(child, GROUP_CHAT, RAW_JID)
        == "P1"
    )


async def test_missing_key_record_with_participant_mappings_refuses_allocation(
    session_factory, clean_db
) -> None:
    """Phase 2A gap (closed in Phase 2B): when the verification record
    is missing but PARTICIPANT mappings already exist, initializing a
    fresh record under the currently-configured secret is refused —
    the provenance of every existing fingerprint would be unknown."""
    child = await _insert_user(session_factory, "+972500000141")
    await _registry(session_factory).resolve_or_allocate(child, GROUP_CHAT, RAW_JID)
    # Simulate record loss: the verification row was dropped while
    # mappings remain.
    async with session_factory() as session:
        await session.execute(text("DELETE FROM guard_identity_key_checks"))
        await session.commit()
    with pytest.raises(GuardIdentityVerificationMissingError) as excinfo:
        await _registry(session_factory).resolve_or_allocate(
            child, GROUP_CHAT, OTHER_PHONE_JID
        )
    message = str(excinfo.value)
    assert "guard_identity_key_checks" in message
    assert "5f" * 32 not in message
    # Nothing was allocated or re-initialized by the refused call.
    async with session_factory() as session:
        participants = (
            await session.execute(
                text("SELECT count(*) FROM guard_participant_identities")
            )
        ).scalar_one()
        checks = (
            await session.execute(
                text("SELECT count(*) FROM guard_identity_key_checks")
            )
        ).scalar_one()
    assert participants == 1
    assert checks == 0


async def test_missing_key_record_with_only_name_key_rows_refuses_allocation(
    session_factory, clean_db
) -> None:
    """The same refusal when only NAME-key rows exist (no sender key at
    all): unverifiable provenance is never silently re-initialized."""
    child = await _insert_user(session_factory, "+972500000142")
    # Create unified name-key rows WITHOUT any sender allocation (a
    # batch where only the monitored child sent messages and mentioned
    # external people) — then drop the verification record.
    from echo_v2.persistence.postgres_guard_identity import (
        PostgresGuardParticipantIdentityRepository,
    )
    from echo_v2.services.guard_identity_registry import (
        GuardParticipantIdentityRegistry,
    )

    registry = GuardParticipantIdentityRegistry(
        PostgresGuardParticipantIdentityRepository(session_factory),
        hmac_secret=SECRET,
    )
    state = await registry.load_unified_state(child, GROUP_CHAT)
    staging = registry.staged_identity_state(
        state,
        {runtime_alias_hash(SECRET, state.scope, "דני"): "P1"},
    )
    # Bump next_label so the staged P1 is a fresh allocation.
    object.__setattr__(state, "next_label", 1)
    await registry.commit_staged(child, GROUP_CHAT, staging)
    async with session_factory() as session:
        await session.execute(text("DELETE FROM guard_identity_key_checks"))
        await session.commit()
    with pytest.raises(GuardIdentityVerificationMissingError):
        await _registry(session_factory).resolve_or_allocate(child, GROUP_CHAT, RAW_JID)


async def test_group_and_newsletter_senders_are_refused_at_allocation(
    session_factory, clean_db
) -> None:
    """Phase 2A gap (closed in Phase 2B): a group or newsletter JID is
    a CHAT identity, never a third-party person — the allocation
    refuses before any write (a label would stand for the
    group/channel itself)."""
    child = await _insert_user(session_factory, "+972500000143")
    registry = _registry(session_factory)
    with pytest.raises(GuardIdentityResolutionError):
        await registry.resolve_or_allocate(child, GROUP_CHAT, GROUP_CHAT)
    with pytest.raises(GuardIdentityResolutionError):
        await registry.resolve_or_allocate(
            child, GROUP_CHAT, "120363402083931628@newsletter"
        )
    with pytest.raises(GuardIdentityResolutionError):
        await registry.resolve_or_allocate_batch(
            child, GROUP_CHAT, [RAW_JID, GROUP_CHAT]
        )
    # Nothing was allocated by the refused calls; the same chat JID
    # remains a valid CHAT identity for scope allocation.
    async with session_factory() as session:
        participants = (
            await session.execute(
                text("SELECT count(*) FROM guard_participant_identities")
            )
        ).scalar_one()
    assert participants == 0
    assert await registry.resolve_or_allocate(child, GROUP_CHAT, RAW_JID) == "P1"


async def test_key_verification_persists_only_a_fingerprint(
    session_factory, clean_db
) -> None:
    """The key-verification row stores a 64-hex HMAC digest of a FIXED
    domain tag — never the secret, never a child/chat/participant
    value, and no identity data."""
    child = await _insert_user(session_factory, "+972500000131")
    await _registry(session_factory).resolve_or_allocate(child, GROUP_CHAT, RAW_JID)
    expected = key_verification_fingerprint(SECRET)
    async with session_factory() as session:
        rows = (
            (
                await session.execute(
                    text(
                        "SELECT id, key_fingerprint, created_at::text "
                        "FROM guard_identity_key_checks"
                    )
                )
            )
            .mappings()
            .all()
        )
    assert len(rows) == 1
    row = dict(rows[0])
    assert row["id"] == 1
    assert row["key_fingerprint"] == expected
    assert len(row["key_fingerprint"]) == 64
    blob = repr(row)
    assert "5f" * 32 not in blob
    for raw in (RAW_PHONE, "@s.whatsapp.net", "@lid", "@g.us"):
        assert raw not in blob


async def test_concurrent_initialization_with_the_same_secret(
    session_factory, clean_db
) -> None:
    """Concurrent first-ever allocations (separate scopes, separate
    sessions, nothing initialized yet) race on the singleton
    verification row and all succeed under one fingerprint."""
    children = [
        await _insert_user(session_factory, f"+972500000{140 + index}")
        for index in range(6)
    ]
    labels = await asyncio.gather(
        *(
            _registry(session_factory).resolve_or_allocate(child, GROUP_CHAT, RAW_JID)
            for child in children
        )
    )
    assert labels == ["P1"] * len(children)
    async with session_factory() as session:
        checks = (
            await session.execute(
                text(
                    "SELECT count(*), count(DISTINCT key_fingerprint) "
                    "FROM guard_identity_key_checks"
                )
            )
        ).one()
        assert checks == (1, 1)


async def test_concurrent_initialization_with_different_secrets(
    session_factory, clean_db
) -> None:
    """Two workers configured with DIFFERENT secrets racing the first
    initialization: exactly one secret wins the singleton row; every
    allocation under a different secret is refused with a mismatch
    and allocates nothing (no partial state, no forked namespace)."""
    child = await _insert_user(session_factory, "+972500000150")
    third_secret = parse_guard_identity_hmac_secret("7a" * 32)

    async def allocate(secret: bytes) -> str:
        return await _registry(session_factory, secret=secret).resolve_or_allocate(
            child, GROUP_CHAT, RAW_JID
        )

    results = await asyncio.gather(
        allocate(SECRET),
        allocate(ROTATED_SECRET),
        allocate(third_secret),
        allocate(SECRET),
        return_exceptions=True,
    )
    winners = [result for result in results if isinstance(result, str)]
    refused = [
        result
        for result in results
        if isinstance(result, GuardIdentitySecretMismatchError)
    ]
    assert len(winners) + len(refused) == len(results)
    # Every winner allocated the SAME participant under the SAME
    # winning secret; every allocation under a different secret was
    # refused.
    assert winners and all(label == "P1" for label in winners)
    assert len(refused) >= 2
    async with session_factory() as session:
        checks = (
            await session.execute(
                text(
                    "SELECT count(*), count(DISTINCT key_fingerprint) "
                    "FROM guard_identity_key_checks"
                )
            )
        ).one()
        assert checks == (1, 1)
        mappings = (
            await session.execute(
                text("SELECT count(*) FROM guard_participant_identities")
            )
        ).scalar_one()
        # Every winner allocated the SAME participant under the winning
        # secret — exactly one mapping row exists.
        assert mappings == 1


# --------------------------------------------------------------------------
# Concurrency
# --------------------------------------------------------------------------


async def test_concurrent_same_participant_returns_one_label(
    session_factory, clean_db
) -> None:
    child = await _insert_user(session_factory, "+972500000115")
    registry = _registry(session_factory)
    labels = await asyncio.gather(
        *(
            registry.resolve_or_allocate(child, GROUP_CHAT, RAW_JID_DEVICE)
            for _ in range(10)
        )
    )
    assert set(labels) == {"P1"}
    async with session_factory() as session:
        count = (
            await session.execute(
                text("SELECT count(*) FROM guard_participant_identities")
            )
        ).scalar_one()
        assert count == 1


async def test_concurrent_different_participants_never_duplicate_labels(
    session_factory, clean_db
) -> None:
    child = await _insert_user(session_factory, "+972500000116")
    registry = _registry(session_factory)
    senders = [f"97250{index:07d}@s.whatsapp.net" for index in range(12)]
    labels = await asyncio.gather(
        *(registry.resolve_or_allocate(child, GROUP_CHAT, sender) for sender in senders)
    )
    assert sorted(labels, key=lambda value: int(value[1:])) == [
        f"P{index}" for index in range(1, len(senders) + 1)
    ]
    async with session_factory() as session:
        rows = (
            await session.execute(
                text(
                    "SELECT count(*), count(DISTINCT participant_label) "
                    "FROM guard_participant_identities"
                )
            )
        ).one()
        assert rows[0] == rows[1] == len(senders)


async def test_concurrent_uncommitted_allocation_serializes_on_commit(
    session_factory, clean_db
) -> None:
    """Caller A's uncommitted allocation holds the scope lock: caller
    B for the SAME participant waits and then returns A's label once A
    commits — a committed mapping and its messages stay consistent."""
    child = await _insert_user(session_factory, "+972500000117")

    async def allocate_and_hold() -> str:
        async with session_factory() as session:
            label = await _registry(session_factory).resolve_or_allocate(
                child, GROUP_CHAT, RAW_JID, session=session
            )
            await asyncio.sleep(0.3)
            await session.commit()
            return label

    async def allocate_waiting() -> str:
        await asyncio.sleep(0.05)
        return await _registry(session_factory).resolve_or_allocate(
            child, GROUP_CHAT, RAW_JID
        )

    first, second = await asyncio.gather(allocate_and_hold(), allocate_waiting())
    assert first == second == "P1"


async def test_transaction_rollback_and_retry(session_factory, clean_db) -> None:
    """A rolled-back allocation never happened: nothing persists, and
    the retry allocates the same label again (labels are only durable
    on commit — never recycled, never orphaned)."""
    child = await _insert_user(session_factory, "+972500000118")
    registry = _registry(session_factory)
    async with session_factory() as session:
        label = await registry.resolve_or_allocate(
            child, GROUP_CHAT, RAW_JID, session=session
        )
        assert label == "P1"
        await registry.resolve_or_allocate(child, GROUP_CHAT, RAW_LID, session=session)
        await session.rollback()
    async with session_factory() as session:
        count = (
            await session.execute(
                text("SELECT count(*) FROM guard_participant_identities")
            )
        ).scalar_one()
        assert count == 0
    # The retry re-allocates the SAME labels (nothing was durable).
    assert await registry.resolve_or_allocate(child, GROUP_CHAT, RAW_JID) == "P1"
    assert await registry.resolve_or_allocate(child, GROUP_CHAT, RAW_LID) == "P2"
    # And a caller-managed COMMIT makes allocations durable.
    async with session_factory() as session:
        await registry.resolve_or_allocate(
            child, GROUP_CHAT, OTHER_PHONE_JID, session=session
        )
        await session.commit()
    assert (
        await registry.resolve_or_allocate(child, GROUP_CHAT, OTHER_PHONE_JID) == "P3"
    )


async def test_batch_allocation_is_idempotent_and_atomic(
    session_factory, clean_db
) -> None:
    child = await _insert_user(session_factory, "+972500000119")
    registry = _registry(session_factory)
    first = await registry.resolve_or_allocate_batch(
        child,
        GROUP_CHAT,
        [RAW_JID, RAW_LID, RAW_JID, OTHER_PHONE_JID],
    )
    assert first == {
        RAW_JID: "P1",
        RAW_LID: "P2",
        OTHER_PHONE_JID: "P3",
    }
    repeat = await registry.resolve_or_allocate_batch(
        child, GROUP_CHAT, [OTHER_PHONE_JID, RAW_LID, RAW_JID]
    )
    assert repeat == first
    async with session_factory() as session:
        count = (
            await session.execute(
                text("SELECT count(*) FROM guard_participant_identities")
            )
        ).scalar_one()
        assert count == 3
    # A rolled-back batch allocates nothing.
    async with session_factory() as session:
        await registry.resolve_or_allocate_batch(
            child, GROUP_CHAT, ["111222333@s.whatsapp.net"], session=session
        )
        await session.rollback()
    assert (
        await registry.resolve_or_allocate(
            child, GROUP_CHAT, "111222333@s.whatsapp.net"
        )
        == "P4"
    )


# --------------------------------------------------------------------------
# Privacy + lifecycle
# --------------------------------------------------------------------------


async def test_registry_persistence_never_stores_original_identities(
    session_factory, clean_db
) -> None:
    """No persisted column carries a phone number, JID, LID or any
    reversible identity — only domain-separated HMAC fingerprints and
    labels."""
    child = await _insert_user(session_factory, "+972500000120")
    registry = _registry(session_factory)
    await registry.resolve_or_allocate_batch(
        child, GROUP_CHAT, [RAW_JID, RAW_LID, OTHER_PHONE_JID]
    )
    async with session_factory() as session:
        rows = (
            (
                await session.execute(
                    text(
                        "SELECT monitored_child_id::text, scope_hash, "
                        "participant_hash, participant_label, "
                        "created_at::text FROM guard_participant_identities"
                    )
                )
            )
            .mappings()
            .all()
        )
    assert len(rows) == 3
    blob = repr([dict(row) for row in rows])
    for raw in (RAW_PHONE, "@s.whatsapp.net", "@lid", "@c.us", "9876543210", "9998887"):
        assert raw not in blob
    # Every identity column is a 64-hex HMAC digest.
    for row in rows:
        assert len(row["scope_hash"]) == 64
        assert len(row["participant_hash"]) == 64


async def test_registry_rows_cascade_with_monitored_child_deletion(
    session_factory, clean_db
) -> None:
    """Deleting the monitored child's account deletes that child's
    registry rows (the messages lifecycle), while other children's
    rows survive."""
    kept_child = await _insert_user(session_factory, "+972500000121")
    deleted_child = await _insert_user(session_factory, "+972500000122")
    registry = _registry(session_factory)
    for child in (kept_child, deleted_child):
        await registry.resolve_or_allocate(child, GROUP_CHAT, RAW_JID)
        await registry.resolve_or_allocate(child, GROUP_CHAT, RAW_LID)
    async with session_factory() as session:
        await session.execute(
            text("DELETE FROM users WHERE id = CAST(:id AS uuid)"),
            {"id": deleted_child},
        )
        await session.commit()
        remaining = (
            await session.execute(
                text(
                    "SELECT monitored_child_id::text, participant_label "
                    "FROM guard_participant_identities ORDER BY participant_label"
                )
            )
        ).all()
    assert [row[1] for row in remaining] == ["P1", "P2"]
    assert {row[0] for row in remaining} == {kept_child}


async def test_label_contract_is_enforced_for_allocations(
    session_factory, clean_db
) -> None:
    """The database enforces the P identifier contract and the key
    constraints behind the advisory lock; a label may legitimately carry
    several keys of one person (unified namespace), but the label format
    and the per-key uniqueness still hold."""
    child = await _insert_user(session_factory, "+972500000123")
    registry = _registry(session_factory)
    await registry.resolve_or_allocate(child, GROUP_CHAT, RAW_JID)
    scope = scope_fingerprint(
        SECRET, monitored_child_id=child, canonical_chat_id=GROUP_CHAT
    )
    other_hash = participant_fingerprint(
        SECRET, scope_hash=scope, canonical_participant_id=RAW_LID
    )
    async with session_factory() as session:
        # A second key of the same person MAY share the label (unified
        # namespace: sender + name keys of one P)…
        await session.execute(
            text(
                "INSERT INTO guard_participant_identities "
                "(monitored_child_id, scope_hash, participant_hash, "
                "participant_label, key_kind) "
                "VALUES (CAST(:child AS uuid), :scope, :hash, 'P1', 'name')"
            ),
            {"child": child, "scope": scope, "hash": other_hash},
        )
        await session.commit()
        # …a name key may legitimately carry ANOTHER label (a historical
        # same-name association — migration 0094), but the same
        # (name, label) pair cannot duplicate…
        await session.execute(
            text(
                "INSERT INTO guard_participant_identities "
                "(monitored_child_id, scope_hash, participant_hash, "
                "participant_label, key_kind) "
                "VALUES (CAST(:child AS uuid), :scope, :hash, 'P2', 'name')"
            ),
            {"child": child, "scope": scope, "hash": other_hash},
        )
        await session.commit()
        with pytest.raises(Exception, match="name_key"):
            await session.execute(
                text(
                    "INSERT INTO guard_participant_identities "
                    "(monitored_child_id, scope_hash, participant_hash, "
                    "participant_label, key_kind) "
                    "VALUES (CAST(:child AS uuid), :scope, :hash, 'P2', 'name')"
                ),
                {"child": child, "scope": scope, "hash": other_hash},
            )
        await session.rollback()
        # …and a malformed label is refused by the check constraint.
        with pytest.raises(Exception, match="label_check"):
            await session.execute(
                text(
                    "INSERT INTO guard_participant_identities "
                    "(monitored_child_id, scope_hash, participant_hash, "
                    "participant_label, key_kind) "
                    "VALUES (CAST(:child AS uuid), :scope, :h2, 'P10000', 'name')"
                ),
                {"child": child, "scope": scope, "h2": "b" * 64},
            )
        await session.rollback()


async def test_capacity_is_checked_before_any_insert_survives_catch_and_commit(
    session_factory, clean_db
) -> None:
    """Batch atomicity under exhaustion: the whole batch's capacity is
    checked BEFORE any mapping is inserted, so a caller that CATCHES
    the exhaustion error and COMMITS the transaction anyway persists
    no partial allocation — no mapping rows were ever written."""
    child = await _insert_user(session_factory, "+972500000160")
    registry = _registry(session_factory)
    await _seed_key_check(session_factory)
    scope = scope_fingerprint(
        SECRET, monitored_child_id=child, canonical_chat_id=GROUP_CHAT
    )
    async with session_factory() as session:
        # Seed P1..P9998 — exactly one label slot remains.
        await session.execute(
            text(
                """
                INSERT INTO guard_participant_identities (
                    monitored_child_id, scope_hash, participant_hash,
                    participant_label)
                SELECT CAST(:child AS uuid), :scope,
                       md5(g::text) || md5(('x' || g)::text), 'P' || g
                  FROM generate_series(1, :max_minus_one) AS g
                """
            ),
            {
                "child": child,
                "scope": scope,
                "max_minus_one": MAX_PARTICIPANT_LABEL - 1,
            },
        )
        await session.commit()

    async def _mapping_count() -> int:
        async with session_factory() as session:
            return int(
                (
                    await session.execute(
                        text("SELECT count(*) FROM guard_participant_identities")
                    )
                ).scalar_one()
            )

    seeded_count = await _mapping_count()
    assert seeded_count == MAX_PARTICIPANT_LABEL - 1

    # A batch needing TWO labels against ONE remaining slot is refused
    # before any insert; the caller catches the error and commits the
    # transaction anyway — no partial allocation may survive.
    async with session_factory() as session:
        with pytest.raises(GuardIdentityExhaustionError) as excinfo:
            await registry.resolve_or_allocate_batch(
                child,
                GROUP_CHAT,
                ["555000111222@lid", "555000111333@lid"],
                session=session,
            )
        assert "never recycled" in str(excinfo.value)
        await session.commit()
    assert await _mapping_count() == seeded_count

    # A batch that fits the remaining capacity exactly still succeeds
    # and is durable.
    assert (
        await registry.resolve_or_allocate(child, GROUP_CHAT, "555000111222@lid")
        == f"P{MAX_PARTICIPANT_LABEL}"
    )
    assert await _mapping_count() == seeded_count + 1

    # The very next allocation is refused (capacity now zero) — and
    # even a caught-and-committed single allocation persists nothing.
    async with session_factory() as session:
        with pytest.raises(GuardIdentityExhaustionError):
            await registry.resolve_or_allocate(
                child, GROUP_CHAT, "555000111333@lid", session=session
            )
        await session.commit()
    assert await _mapping_count() == seeded_count + 1
    # Existing participants keep their labels at exhaustion.
    assert (
        await registry.resolve_or_allocate(child, GROUP_CHAT, "555000111222@lid")
        == f"P{MAX_PARTICIPANT_LABEL}"
    )


async def test_repository_empty_batch_is_a_no_op(session_factory, clean_db) -> None:
    """The repository contract handles an empty fingerprint list
    without touching the lock, the key check or any allocation."""
    repository = PostgresGuardParticipantIdentityRepository(session_factory)
    assert (
        await repository.resolve_or_allocate_batch(
            monitored_child_id=str(uuid.uuid4()),
            scope_hash="a" * 64,
            participant_hashes=[],
            key_fingerprint=key_verification_fingerprint(SECRET),
        )
        == {}
    )
    async with session_factory() as session:
        checks = (
            await session.execute(
                text("SELECT count(*) FROM guard_identity_key_checks")
            )
        ).scalar_one()
        assert checks == 0


async def test_sender_alias_keys_and_multi_label_names(
    session_factory, clean_db
) -> None:
    """Migration 0094: sender keys stay one-per-scope; a name hash may
    carry SEVERAL labels (never overwritten, never merged); the alias
    kind persists a sender's push-name HMAC bound to their own P."""
    child = await _insert_user(session_factory, "+972500000171")
    registry = _registry(session_factory)
    await registry.resolve_or_allocate(child, GROUP_CHAT, RAW_JID)
    scope = scope_fingerprint(
        SECRET, monitored_child_id=child, canonical_chat_id=GROUP_CHAT
    )
    name_hash = runtime_alias_hash(SECRET, scope, "דנה")
    async with session_factory() as session:
        # Two DIFFERENT labels for the same name — a historical
        # same-name ambiguity, both associations preserved.
        for label in ("P2", "P5"):
            await session.execute(
                text(
                    "INSERT INTO guard_participant_identities"
                    " (monitored_child_id, scope_hash, participant_hash,"
                    "  participant_label, key_kind)"
                    " VALUES (CAST(:child AS uuid), :scope, :hash, :label, 'alias')"
                ),
                {"child": child, "scope": scope, "hash": name_hash, "label": label},
            )
        await session.commit()
        # The same (name, label) pair twice is refused by the partial
        # unique index — never duplicated.
        with pytest.raises(Exception, match="name_key"):
            await session.execute(
                text(
                    "INSERT INTO guard_participant_identities"
                    " (monitored_child_id, scope_hash, participant_hash,"
                    "  participant_label, key_kind)"
                    " VALUES (CAST(:child AS uuid), :scope, :hash, 'P2', 'alias')"
                ),
                {"child": child, "scope": scope, "hash": name_hash},
            )
        await session.rollback()
        # A sender key may not duplicate either.
        sender_hash = participant_fingerprint(
            SECRET, scope_hash=scope, canonical_participant_id=RAW_LID
        )
        await session.execute(
            text(
                "INSERT INTO guard_participant_identities"
                " (monitored_child_id, scope_hash, participant_hash,"
                "  participant_label, key_kind)"
                " VALUES (CAST(:child AS uuid), :scope, :hash, 'P3', 'sender')"
            ),
            {"child": child, "scope": scope, "hash": sender_hash},
        )
        await session.commit()
        with pytest.raises(Exception, match="sender_key"):
            await session.execute(
                text(
                    "INSERT INTO guard_participant_identities"
                    " (monitored_child_id, scope_hash, participant_hash,"
                    "  participant_label, key_kind)"
                    " VALUES (CAST(:child AS uuid), :scope, :hash, 'P4', 'sender')"
                ),
                {"child": child, "scope": scope, "hash": sender_hash},
            )
        await session.rollback()
    # The unified load surfaces the collision and keeps unique names.
    state = await registry.load_unified_state(child, GROUP_CHAT)
    assert state.collision_keys == {name_hash: ["P2", "P5"]}
    assert state.sender_keys == {
        participant_fingerprint(
            SECRET, scope_hash=scope, canonical_participant_id=RAW_JID
        ): "P1",
        sender_hash: "P3",
    }
    assert state.name_keys == {}
    assert state.alias_candidates[name_hash] == ["P2", "P5"]


async def test_alias_persistence_on_sender_allocation(
    session_factory, clean_db
) -> None:
    """Whenever a sender receives or reuses a P, their push-name HMAC
    is persisted as an alias of that identifier — idempotently."""
    child = await _insert_user(session_factory, "+972500000172")
    registry = _registry(session_factory)
    resolution = await registry.resolve_or_allocate_senders(
        child, GROUP_CHAT, [(RAW_JID, "שלומי")]
    )
    assert resolution.labels == {"972501234567@s.whatsapp.net": "P1"}
    scope = scope_fingerprint(
        SECRET, monitored_child_id=child, canonical_chat_id=GROUP_CHAT
    )
    async with session_factory() as session:
        rows = (
            await session.execute(
                text(
                    "SELECT participant_label, key_kind"
                    " FROM guard_participant_identities"
                    " WHERE participant_hash = :hash"
                ),
                {"hash": runtime_alias_hash(SECRET, scope, "שלומי")},
            )
        ).fetchall()
    assert rows == [("P1", "alias")]
    # A second allocation of the SAME sender (idempotent retry) adds
    # no duplicate alias row.
    await registry.resolve_or_allocate_senders(child, GROUP_CHAT, [(RAW_JID, "שלומי")])
    async with session_factory() as session:
        count = (
            await session.execute(
                text(
                    "SELECT count(*) FROM guard_participant_identities"
                    " WHERE participant_hash = :hash"
                ),
                {"hash": runtime_alias_hash(SECRET, scope, "שלומי")},
            )
        ).scalar_one()
    assert count == 1
