"""Postgres integration tests for the stable-mode ingestion failure records.

Migration ``0092`` (``waha_ingestion_failures`` + the inbox
``content_sha256`` column) is exercised by running against the migrated
testcontainer; these tests pin the repository contract: triple-keyed
lookups, attempt bumps with an atomic backoff schedule, the terminal
threshold, and the active/terminal counts.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import text

from echo_v2.persistence.postgres_waha_ingestion_failures import (
    PostgresWahaIngestionFailureRepository,
)

pytestmark = pytest.mark.asyncio

KEY = ("session-1", "msg-1", "a" * 64)


async def test_record_failure_first_attempt(session_factory, clean_db) -> None:
    repo = PostgresWahaIngestionFailureRepository(session_factory)
    record = await repo.record_failure(
        session=KEY[0],
        message_id=KEY[1],
        sha256=KEY[2],
        failure_code="review_required",
        batch_id="b1",
        max_attempts=3,
        backoff_base_seconds=60,
    )
    assert record.attempts == 1
    assert not record.terminal
    assert record.failure_code == "review_required"
    # The backoff schedule is computed atomically with the bump.
    assert record.next_retry_at > datetime.now(timezone.utc) + timedelta(seconds=50)


async def test_record_failure_bumps_until_terminal(session_factory, clean_db) -> None:
    repo = PostgresWahaIngestionFailureRepository(session_factory)
    for expected_attempts in (1, 2):
        record = await repo.record_failure(
            session=KEY[0],
            message_id=KEY[1],
            sha256=KEY[2],
            failure_code="review_required",
            batch_id="b1",
            max_attempts=3,
            backoff_base_seconds=60,
        )
        assert record.attempts == expected_attempts
        assert not record.terminal
    terminal = await repo.record_failure(
        session=KEY[0],
        message_id=KEY[1],
        sha256=KEY[2],
        failure_code="review_required",
        batch_id="b1",
        max_attempts=3,
        backoff_base_seconds=60,
    )
    assert terminal.attempts == 3
    assert terminal.terminal
    active, terminal_count = await repo.counts()
    assert (active, terminal_count) == (0, 1)


async def test_get_many_returns_only_existing_triples(
    session_factory, clean_db
) -> None:
    repo = PostgresWahaIngestionFailureRepository(session_factory)
    await repo.record_failure(
        session=KEY[0],
        message_id=KEY[1],
        sha256=KEY[2],
        failure_code="provider_error",
        batch_id="b1",
        max_attempts=2,
        backoff_base_seconds=1,
    )
    records = await repo.get_many([KEY, ("s", "m", "z" * 64)])
    assert set(records) == {KEY}
    assert records[KEY].failure_code == "provider_error"


async def test_inbox_content_sha256_column_exists(session_factory, clean_db) -> None:
    # Migration 0092 added the nullable content digest column; legacy
    # writes leave it NULL.
    async with session_factory() as session:
        await session.execute(
            text(
                "INSERT INTO waha_event_inbox (session, message_id, chat_jid,"
                " whatsapp_timestamp, from_me, is_real, data, sha256, seq,"
                " agent_first_seen_at, batch_id)"
                " VALUES ('s', 'm', 'c', now(), 0, 0, '{}', 'h', 1, now(), 'b')"
            )
        )
        await session.commit()
        value = (
            await session.execute(text("SELECT content_sha256 FROM waha_event_inbox"))
        ).scalar_one()
    assert value is None


async def test_record_failure_terminal_on_first_attempt_at_max_one(
    session_factory, clean_db
) -> None:
    """A fresh record whose FIRST attempt already equals the budget
    (``max_attempts=1``) is terminal immediately — the insert branch
    computes the flag exactly like the conflict update."""
    repo = PostgresWahaIngestionFailureRepository(session_factory)
    record = await repo.record_failure(
        session=KEY[0],
        message_id=KEY[1],
        sha256=KEY[2],
        failure_code="chat_identity_invalid",
        batch_id="b1",
        max_attempts=1,
        backoff_base_seconds=60,
    )
    assert record.attempts == 1
    assert record.terminal


async def test_clear_failure_recovers_the_exact_triple(
    session_factory, clean_db
) -> None:
    """``clear_failure`` is the recovery point: it deletes exactly the
    requested triple (the gate's self-heal path and the operator
    procedure share it) and reports whether a row existed."""
    repo = PostgresWahaIngestionFailureRepository(session_factory)
    await repo.record_failure(
        session=KEY[0],
        message_id=KEY[1],
        sha256=KEY[2],
        failure_code="chat_identity_invalid",
        batch_id="b1",
        max_attempts=3,
        backoff_base_seconds=60,
    )
    other = ("session-1", "msg-2", "b" * 64)
    await repo.record_failure(
        session=other[0],
        message_id=other[1],
        sha256=other[2],
        failure_code="provider_error",
        batch_id="b1",
        max_attempts=3,
        backoff_base_seconds=60,
    )
    assert await repo.clear_failure(session=KEY[0], message_id=KEY[1], sha256=KEY[2])
    # a second clear of the same triple is a no-op
    assert not await repo.clear_failure(
        session=KEY[0], message_id=KEY[1], sha256=KEY[2]
    )
    records = await repo.get_many([KEY, other])
    assert set(records) == {other}
    active, terminal_count = await repo.counts()
    assert (active, terminal_count) == (1, 0)
