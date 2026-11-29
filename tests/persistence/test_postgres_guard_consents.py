"""Postgres-backed guardian consent audit trail tests."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from echo_v2.domain.guard_consent import GuardianConsentRecord
from echo_v2.persistence.postgres_guard import PostgresGuardianConsentRepository
from tests.persistence.conftest import insert_user

pytestmark = pytest.mark.asyncio


def _record(
    guardian: str,
    child: str,
    *,
    provider_event_id: str | None = None,
    consented_at: datetime | None = None,
) -> GuardianConsentRecord:
    return GuardianConsentRecord(
        guardian_user_id=guardian,
        child_user_id=child,
        consented_at=consented_at or datetime.now(timezone.utc),
        privacy_policy_version="2026-11-29.1",
        privacy_policy_sha256="deadbeef" * 8,
        consent_message_version="2026-11-29.auth.1",
        consent_message_snapshot="🛡️ רגע לפני שמחברים את Echo Guard…",
        provider_event_id=provider_event_id,
    )


async def test_record_and_fetch_consent(session_factory, clean_db) -> None:
    guardian = await insert_user(session_factory, "+972546610653")
    child = await insert_user(session_factory, "+972546610654")
    repo = PostgresGuardianConsentRepository(session_factory)

    stamp = datetime(2026, 11, 29, 12, 0, 0, tzinfo=timezone.utc)
    await repo.record_consent(
        _record(guardian, child, provider_event_id="wa-evt-1", consented_at=stamp)
    )

    records = await repo.get_for_pair(guardian_user_id=guardian, child_user_id=child)
    assert len(records) == 1
    stored = records[0]
    assert stored.guardian_user_id == guardian
    assert stored.child_user_id == child
    assert stored.consented_at == stamp
    assert stored.privacy_policy_version == "2026-11-29.1"
    assert stored.privacy_policy_sha256 == "deadbeef" * 8
    assert stored.consent_message_version == "2026-11-29.auth.1"
    assert stored.consent_message_snapshot == "🛡️ רגע לפני שמחברים את Echo Guard…"
    assert stored.provider_event_id == "wa-evt-1"
    assert stored.id is not None

    fetched = await repo.get_by_provider_event_id("wa-evt-1")
    assert fetched is not None
    assert fetched.id == stored.id


async def test_duplicate_provider_event_is_deduplicated(
    session_factory, clean_db
) -> None:
    guardian = await insert_user(session_factory, "+972546610653")
    child = await insert_user(session_factory, "+972546610654")
    repo = PostgresGuardianConsentRepository(session_factory)

    await repo.record_consent(_record(guardian, child, provider_event_id="wa-evt-dup"))
    await repo.record_consent(_record(guardian, child, provider_event_id="wa-evt-dup"))

    records = await repo.get_for_pair(guardian_user_id=guardian, child_user_id=child)
    assert len(records) == 1


async def test_multiple_acceptances_are_append_only(session_factory, clean_db) -> None:
    guardian = await insert_user(session_factory, "+972546610653")
    child = await insert_user(session_factory, "+972546610654")
    repo = PostgresGuardianConsentRepository(session_factory)

    first = datetime(2026, 11, 29, 12, 0, 0, tzinfo=timezone.utc)
    second = datetime(2026, 11, 29, 13, 0, 0, tzinfo=timezone.utc)
    await repo.record_consent(
        _record(guardian, child, provider_event_id="wa-evt-a", consented_at=first)
    )
    await repo.record_consent(
        _record(guardian, child, provider_event_id="wa-evt-b", consented_at=second)
    )

    records = await repo.get_for_pair(guardian_user_id=guardian, child_user_id=child)
    assert [r.consented_at for r in records] == [first, second]


async def test_consent_is_enrollment_scoped(session_factory, clean_db) -> None:
    guardian = await insert_user(session_factory, "+972546610653")
    child_a = await insert_user(session_factory, "+972546610654")
    child_b = await insert_user(session_factory, "+972546610655")
    repo = PostgresGuardianConsentRepository(session_factory)

    await repo.record_consent(_record(guardian, child_a, provider_event_id="wa-evt-a"))

    assert (
        await repo.get_for_pair(guardian_user_id=guardian, child_user_id=child_b) == []
    )
    assert await repo.get_by_provider_event_id("wa-evt-a") is not None
    assert await repo.get_by_provider_event_id("wa-evt-missing") is None


async def test_consent_records_cascade_with_user_deletion(
    session_factory, clean_db
) -> None:
    """Account deletion (users row) cascades to the consent audit trail."""
    from sqlalchemy import text

    guardian = await insert_user(session_factory, "+972546610653")
    child = await insert_user(session_factory, "+972546610654")
    repo = PostgresGuardianConsentRepository(session_factory)
    await repo.record_consent(_record(guardian, child, provider_event_id="wa-evt-x"))

    async with session_factory() as session:
        await session.execute(
            text("DELETE FROM users WHERE id = :id"), {"id": guardian}
        )
        await session.commit()

    assert await repo.get_by_provider_event_id("wa-evt-x") is None
