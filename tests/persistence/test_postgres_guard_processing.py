"""Postgres-backed tests for bounded incremental Guard processing.

Covers the migration 0079 lifecycle (column, partial index, backfill),
the pending-selection / boundary-window / marking queries, the
`advance_processing_checkpoint` / `drain_if_no_pending` transactions and the
per-chat advisory lock. Requires Docker (Testcontainers).
"""

from __future__ import annotations

import asyncio
import os
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from echo_v2.domain.chat import Message
from echo_v2.persistence.guard_chat_lock import PostgresGuardChatLock
from echo_v2.persistence.guard_simple_repositories import (
    GuardProcessingIntegrityError,
)
from echo_v2.persistence.postgres_chat import PostgresMessageRepository
from echo_v2.persistence.postgres_guard_simple import (
    PostgresGuardSimpleAssessmentRepository,
)
from echo_v2.ports.whatsapp import MessageDirection
from tests.persistence.conftest import insert_user

pytestmark = pytest.mark.asyncio

NOW = datetime(2026, 10, 16, 10, tzinfo=timezone.utc)
CHAT = "chat@c.us"


async def _seed_connection(session_factory, user_id: str) -> str:
    from sqlalchemy import text

    async with session_factory() as session:
        result = await session.execute(
            text(
                "INSERT INTO whatsapp_connections "
                "(user_id, provider, provider_connection_id, credentials, "
                " webhook_token_hash, connection_status) "
                "VALUES (:uid, 'baileys', :pid, :creds, :wh, 'connected') "
                "RETURNING id"
            ),
            {
                "uid": user_id,
                "pid": str(uuid.uuid4()),
                "creds": b"encrypted",
                "wh": b"hash",
            },
        )
        conn_id = str(result.scalar_one())
        await session.commit()
    return conn_id


async def _seed_chat_state(
    session_factory,
    child: str,
    conn_id: str,
    *,
    activity_version: int = 1,
    next_analysis_at: datetime | None = NOW,
) -> None:
    from sqlalchemy import text

    async with session_factory() as session:
        await session.execute(
            text(
                "INSERT INTO guard_chat_state "
                "(child_user_id, chat_id, activity_version, last_message_at, "
                " last_analyzed_version, connection_id, pending_since, "
                " next_analysis_at, is_group) "
                "VALUES (:child, :chat, :version, :at, 0, :conn, :at, :next, false)"
            ),
            {
                "child": child,
                "chat": CHAT,
                "version": activity_version,
                "at": NOW,
                "conn": conn_id,
                "next": next_analysis_at,
            },
        )
        await session.commit()


def _message(
    label: str,
    user_id: str,
    conn_id: str,
    at: datetime,
    *,
    chat_id: str = CHAT,
) -> Message:
    return Message(
        id=str(uuid.uuid4()),
        user_id=user_id,
        connection_id=conn_id,
        chat_id=chat_id,
        provider_message_id=f"provider-{label}",
        direction=MessageDirection.INBOUND,
        sender_id="peer",
        timestamp=at,
        message_type="text",
        text=label,
    )


async def _insert_message_with_created_at(
    session_factory,
    label: str,
    user_id: str,
    conn_id: str,
    at: datetime,
    created_at: datetime,
) -> None:
    from sqlalchemy import text

    async with session_factory() as session:
        await session.execute(
            text(
                "INSERT INTO messages "
                "(id, user_id, connection_id, chat_id, provider_message_id, "
                " direction, sender_id, timestamp, message_type, text, created_at) "
                "VALUES (CAST(:mid AS uuid), CAST(:uid AS uuid), CAST(:conn AS uuid),"
                "        :chat, :pid, 'inbound', 'peer', :at, 'text', :label,"
                "        :created)"
            ),
            {
                "mid": str(uuid.uuid4()),
                "uid": user_id,
                "conn": conn_id,
                "chat": CHAT,
                "pid": f"provider-{label}",
                "at": at,
                "label": label,
                "created": created_at,
            },
        )
        await session.commit()


async def _fetch_state(session_factory, child: str):
    from sqlalchemy import text

    async with session_factory() as session:
        row = (
            await session.execute(
                text(
                    "SELECT activity_version, last_analyzed_version, "
                    "pending_since, next_analysis_at, next_analysis_reason "
                    "FROM guard_chat_state WHERE child_user_id = :child "
                    "AND chat_id = :chat"
                ),
                {"child": child, "chat": CHAT},
            )
        ).one()
    return row


def _assessment(child: str, conn_id: str) -> object:
    from echo_v2.domain.guard_simple import ChildRole, SafetyAssessment

    return SafetyAssessment(
        child_user_id=child,
        connection_id=conn_id,
        chat_id=CHAT,
        chat_type="private",
        timezone="Asia/Jerusalem",
        window_start=NOW.replace(hour=0),
        window_end=NOW,
        parent_should_know=False,
        child_role=ChildRole.PARTICIPANT,
        summary="summary",
        reason="reason",
        evidence_message_ids=(),
        model="test",
        prompt_version="test",
        analyzer_version="test",
        created_at=NOW,
    )


# --- migration 0079 lifecycle --------------------------------------------------


async def test_guard_message_processed_migration_backfill_and_downgrade(
    session_factory, engine, clean_db
) -> None:
    """Downgrade to 0078 drops the column; re-upgrading restores it and
    backfills every existing row as processed."""
    from alembic import command
    from alembic.config import Config
    from sqlalchemy import inspect, text

    from echo_v2.persistence.db import alembic_config_path

    user = await insert_user(session_factory)
    conn_id = await _seed_connection(session_factory, user)
    messages = PostgresMessageRepository(session_factory)
    for index in range(3):
        await messages.save(
            _message(f"m{index}", user, conn_id, NOW - timedelta(minutes=index + 1))
        )

    cfg = Config(str(alembic_config_path()))
    cfg.set_main_option(
        "sqlalchemy.url", engine.url.render_as_string(hide_password=False)
    )
    saved_url = os.environ.get("DATABASE_URL")
    os.environ["DATABASE_URL"] = ""
    try:
        command.downgrade(cfg, "0078_guard_review_samples")

        async with engine.connect() as conn:
            columns = await conn.run_sync(
                lambda sync: [c["name"] for c in inspect(sync).get_columns("messages")]
            )
        assert "guard_processed_at" not in columns

        command.upgrade(cfg, "head")

        async with engine.connect() as conn:
            columns = await conn.run_sync(
                lambda sync: [c["name"] for c in inspect(sync).get_columns("messages")]
            )
            indexes = await conn.execute(
                text(
                    "SELECT indexname FROM pg_indexes "
                    "WHERE tablename = 'messages' "
                    "AND indexname = 'ix_messages_guard_pending'"
                )
            )
        assert "guard_processed_at" in columns
        assert [row[0] for row in indexes] == ["ix_messages_guard_pending"]

        # Every pre-upgrade row was backfilled as processed.
        assert await messages.count_pending_for_guard(user_id=user, chat_id=CHAT) == 0

        # Freshly ingested messages start pending again.
        await messages.save(_message("fresh", user, conn_id, NOW))
        assert await messages.count_pending_for_guard(user_id=user, chat_id=CHAT) == 1
    finally:
        command.upgrade(cfg, "head")
        if saved_url is not None:
            os.environ["DATABASE_URL"] = saved_url
        else:
            os.environ.pop("DATABASE_URL", None)


# --- pending selection, marking and boundary windows ----------------------------


async def test_pending_selection_marking_and_counting(session_factory, clean_db):
    user = await insert_user(session_factory)
    conn_id = await _seed_connection(session_factory, user)
    messages = PostgresMessageRepository(session_factory)
    for index in range(5):
        await messages.save(
            _message(f"m{index}", user, conn_id, NOW - timedelta(minutes=5 - index))
        )
    # A message from another chat must not leak in.
    await messages.save(_message("other", user, conn_id, NOW, chat_id="other@c.us"))

    pending = await messages.list_pending_for_guard(
        user_id=user, chat_id=CHAT, limit=40
    )
    assert [item.text for item in pending] == [f"m{i}" for i in range(5)]
    assert await messages.count_pending_for_guard(user_id=user, chat_id=CHAT) == 5

    labels = {item.text: item.id for item in pending}
    marked = await messages.mark_guard_processed(
        [labels["m0"], labels["m1"]], processed_at=NOW
    )
    assert marked == 2
    # Idempotent re-marking is a no-op.
    assert await messages.mark_guard_processed([labels["m0"]], processed_at=NOW) == 0
    assert await messages.count_pending_for_guard(user_id=user, chat_id=CHAT) == 3
    pending = await messages.list_pending_for_guard(
        user_id=user, chat_id=CHAT, limit=40
    )
    assert [item.text for item in pending] == ["m2", "m3", "m4"]


async def test_window_boundary_tie_break_uses_created_at(session_factory, clean_db):
    user = await insert_user(session_factory)
    conn_id = await _seed_connection(session_factory, user)
    messages = PostgresMessageRepository(session_factory)
    same = NOW - timedelta(minutes=10)
    await _insert_message_with_created_at(
        session_factory, "tie-a", user, conn_id, same, NOW - timedelta(minutes=3)
    )
    await _insert_message_with_created_at(
        session_factory, "tie-b", user, conn_id, same, NOW - timedelta(minutes=2)
    )
    await _insert_message_with_created_at(
        session_factory, "tie-c", user, conn_id, same, NOW - timedelta(minutes=1)
    )
    await _insert_message_with_created_at(
        session_factory, "later", user, conn_id, NOW - timedelta(minutes=5), NOW
    )
    boundary = next(
        item
        for item in await messages.list_pending_for_guard(
            user_id=user, chat_id=CHAT, limit=4
        )
        if item.text == "tie-b"
    )

    window = await messages.list_for_chat_window(
        user_id=user,
        chat_id=CHAT,
        since=NOW - timedelta(hours=12),
        until=NOW + timedelta(minutes=1),
        limit=50,
        boundary=boundary,
    )

    # tie-a (earlier created_at) is included; tie-c and later are excluded.
    assert [item.text for item in window.messages] == ["tie-a", "tie-b"]
    assert window.omitted_message_count == 0


# --- commit, checkpoint and drain ------------------------------------------------


async def test_commit_allows_version_drift_and_checkpoint_schedules_backlog(
    session_factory, clean_db
):
    user = await insert_user(session_factory)
    conn_id = await _seed_connection(session_factory, user)
    messages = PostgresMessageRepository(session_factory)
    for index in range(5):
        await messages.save(
            _message(f"m{index}", user, conn_id, NOW - timedelta(minutes=5 - index))
        )
    # The chat version moves past the analysis target mid-flight.
    await _seed_chat_state(session_factory, user, conn_id, activity_version=6)
    repo = PostgresGuardSimpleAssessmentRepository(session_factory)

    status, assessment_id = await repo.commit_if_current(
        child_user_id=user,
        chat_id=CHAT,
        target_version=5,
        assessment=_assessment(user, conn_id),
    )
    assert status == "committed" and assessment_id

    pending = await messages.list_pending_for_guard(
        user_id=user, chat_id=CHAT, limit=40
    )
    labels = {item.text: item.id for item in pending}
    checkpoint, remaining = await repo.advance_processing_checkpoint(
        child_user_id=user,
        chat_id=CHAT,
        processed_message_ids=[labels["m0"], labels["m1"]],
        analyzed_at=NOW,
        parent_should_know=False,
    )
    assert checkpoint == "scheduled" and remaining == 3
    state = await _fetch_state(session_factory, user)
    assert state.next_analysis_at == NOW
    assert state.next_analysis_reason == "bounded_batch_backlog"
    assert state.last_analyzed_version == 0

    # Draining the final batch clears the schedule.
    checkpoint, remaining = await repo.advance_processing_checkpoint(
        child_user_id=user,
        chat_id=CHAT,
        processed_message_ids=[labels["m2"], labels["m3"], labels["m4"]],
        analyzed_at=NOW,
        parent_should_know=False,
    )
    assert checkpoint == "drained" and remaining == 0
    state = await _fetch_state(session_factory, user)
    assert state.next_analysis_at is None
    assert state.pending_since is None
    assert state.last_analyzed_version == state.activity_version


async def test_checkpoint_partial_marking_is_an_integrity_failure(
    session_factory, clean_db
):
    user = await insert_user(session_factory)
    conn_id = await _seed_connection(session_factory, user)
    messages = PostgresMessageRepository(session_factory)
    for index in range(3):
        await messages.save(
            _message(f"m{index}", user, conn_id, NOW - timedelta(minutes=3 - index))
        )
    await _seed_chat_state(session_factory, user, conn_id)
    repo = PostgresGuardSimpleAssessmentRepository(session_factory)
    pending = await messages.list_pending_for_guard(
        user_id=user, chat_id=CHAT, limit=40
    )
    labels = {item.text: item.id for item in pending}
    await messages.mark_guard_processed([labels["m1"]], processed_at=NOW)

    with pytest.raises(GuardProcessingIntegrityError):
        await repo.advance_processing_checkpoint(
            child_user_id=user,
            chat_id=CHAT,
            processed_message_ids=[labels["m0"], labels["m1"], labels["m2"]],
            analyzed_at=NOW,
        )

    # The transaction rolled back: m0/m2 remain pending, schedule untouched.
    assert await messages.count_pending_for_guard(user_id=user, chat_id=CHAT) == 2
    state = await _fetch_state(session_factory, user)
    assert state.next_analysis_at == NOW
    assert state.last_analyzed_version == 0


async def test_drain_clears_only_when_no_pending(session_factory, clean_db):
    user = await insert_user(session_factory)
    conn_id = await _seed_connection(session_factory, user)
    messages = PostgresMessageRepository(session_factory)
    first = _message("m0", user, conn_id, NOW - timedelta(minutes=1))
    await messages.save(first)
    await _seed_chat_state(session_factory, user, conn_id)
    repo = PostgresGuardSimpleAssessmentRepository(session_factory)

    assert await repo.drain_if_no_pending(user, CHAT, analyzed_at=NOW) is False
    state = await _fetch_state(session_factory, user)
    assert state.next_analysis_at == NOW

    await messages.mark_guard_processed([first.id], processed_at=NOW)
    assert await repo.drain_if_no_pending(user, CHAT, analyzed_at=NOW) is True
    state = await _fetch_state(session_factory, user)
    assert state.next_analysis_at is None
    assert state.last_analyzed_version == state.activity_version


async def test_drain_race_with_concurrent_ingest_keeps_schedule(
    session_factory, clean_db
):
    """An ingest blocked on the state row lock cannot lose its schedule:
    after the drain commits, the ingest's next_analysis_at applies."""
    from sqlalchemy import text

    user = await insert_user(session_factory)
    conn_id = await _seed_connection(session_factory, user)
    await _seed_chat_state(session_factory, user, conn_id)
    repo = PostgresGuardSimpleAssessmentRepository(session_factory)

    ingest_message = _message("in-flight", user, conn_id, NOW)
    quiet_period = timedelta(minutes=5)

    async def concurrent_ingest() -> None:
        async with session_factory() as session:
            await session.execute(
                text(
                    "INSERT INTO messages "
                    "(id, user_id, connection_id, chat_id, provider_message_id, "
                    " direction, sender_id, timestamp, message_type, text) "
                    "VALUES (CAST(:mid AS uuid), CAST(:uid AS uuid), "
                    "        CAST(:conn AS uuid), :chat, :pid, 'inbound', 'peer',"
                    "        :at, 'text', :label)"
                ),
                {
                    "mid": ingest_message.id,
                    "uid": user,
                    "conn": conn_id,
                    "chat": CHAT,
                    "pid": ingest_message.provider_message_id,
                    "at": ingest_message.timestamp,
                    "label": ingest_message.text,
                },
            )
            # Yield so the drain locks the state row first; this upsert then
            # blocks on the row lock and applies after the drain commits.
            await asyncio.sleep(0.1)
            await session.execute(
                text(
                    "UPDATE guard_chat_state SET next_analysis_at = :next, "
                    "pending_since = COALESCE(pending_since, :at), "
                    "activity_version = activity_version + 1 "
                    "WHERE child_user_id = :child AND chat_id = :chat"
                ),
                {
                    "next": ingest_message.timestamp + quiet_period,
                    "at": ingest_message.timestamp,
                    "child": user,
                    "chat": CHAT,
                },
            )
            await session.commit()

    task = asyncio.create_task(concurrent_ingest())
    # The drain counts only COMMITTED messages: the in-flight insert is
    # invisible, the schedule is cleared, and the ingest then re-schedules.
    await asyncio.sleep(0.05)
    assert await repo.drain_if_no_pending(user, CHAT, analyzed_at=NOW) is True
    await task

    state = await _fetch_state(session_factory, user)
    assert state.next_analysis_at == ingest_message.timestamp + quiet_period
    assert state.pending_since == ingest_message.timestamp


# --- per-chat advisory lock -------------------------------------------------------


async def test_postgres_guard_chat_lock_is_per_chat_and_released(
    session_factory, clean_db
):
    lock = PostgresGuardChatLock(session_factory)

    async with lock.try_acquire(child_user_id="child-a", chat_id=CHAT) as first:
        assert first is True
        async with lock.try_acquire(child_user_id="child-a", chat_id=CHAT) as second:
            assert second is False
        async with lock.try_acquire(
            child_user_id="child-a", chat_id="group@g.us"
        ) as other_chat:
            assert other_chat is True
        async with lock.try_acquire(
            child_user_id="child-b", chat_id=CHAT
        ) as other_child:
            assert other_child is True

    async with lock.try_acquire(child_user_id="child-a", chat_id=CHAT) as reacquired:
        assert reacquired is True


async def test_postgres_guard_chat_lock_released_on_failure(session_factory, clean_db):
    lock = PostgresGuardChatLock(session_factory)

    with pytest.raises(RuntimeError, match="boom"):
        async with lock.try_acquire(child_user_id="child", chat_id=CHAT) as acquired:
            assert acquired is True
            raise RuntimeError("boom")

    async with lock.try_acquire(child_user_id="child", chat_id=CHAT) as reacquired:
        assert reacquired is True
