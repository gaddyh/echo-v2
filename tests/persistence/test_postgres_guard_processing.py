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
from echo_v2.persistence.chat_repositories import AnalysisTarget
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
    last_analyzed_version: int = 0,
) -> None:
    from sqlalchemy import text

    async with session_factory() as session:
        await session.execute(
            text(
                "INSERT INTO guard_chat_state "
                "(child_user_id, chat_id, activity_version, last_message_at, "
                " last_analyzed_version, connection_id, pending_since, "
                " next_analysis_at, is_group) "
                "VALUES (:child, :chat, :version, :at, :analyzed, :conn, "
                "        CASE WHEN :analyzed >= :version THEN NULL ELSE :at END, "
                "        :next, false)"
            ),
            {
                "child": child,
                "chat": CHAT,
                "version": activity_version,
                "analyzed": last_analyzed_version,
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
                    "last_message_at, pending_since, next_analysis_at, "
                    "next_analysis_reason "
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


async def test_out_of_order_straggler_fits_via_reanchored_window(
    session_factory, clean_db
):
    """An out-of-order pending straggler older than >= cap newer same-day
    messages falls outside the capped window ending at the batch boundary;
    the builder must reduce the batch to the straggler so every selected
    pending message is inside the analyzer input (pre-fix: permanent
    GuardProcessingIntegrityError on every run)."""
    from echo_v2.services.guard_conversation import SimpleGuardConversationBuilder

    user = await insert_user(session_factory)
    conn_id = await _seed_connection(session_factory, user)
    messages = PostgresMessageRepository(session_factory)
    straggler = _message("straggler", user, conn_id, NOW - timedelta(minutes=500))
    await messages.save(straggler)
    processed = []
    for index in range(1, 56):
        item = _message(
            f"p{index}", user, conn_id, NOW - timedelta(minutes=500 - index)
        )
        await messages.save(item)
        processed.append(item.id)
    await messages.mark_guard_processed(processed, processed_at=NOW)
    late = [
        _message(f"q{index}", user, conn_id, NOW - timedelta(minutes=10 - index * 3))
        for index in range(3)
    ]
    for item in late:
        await messages.save(item)
    builder = SimpleGuardConversationBuilder(messages)

    async def build() -> object:
        return await builder.build(
            child_user_id=user,
            child_name="Shay",
            connection_id=conn_id,
            chat_id=CHAT,
            timezone_name="Asia/Jerusalem",
            as_of=NOW,
        )

    conversation = await build()

    # The batch reduced to the straggler; every pending id is in the window.
    assert conversation.pending_message_ids == (straggler.id,)
    assert [item.id for item in conversation.messages] == [straggler.id]
    assert len(conversation.messages) <= 50

    # After the straggler is marked, the remaining pendings process normally.
    await messages.mark_guard_processed([straggler.id], processed_at=NOW)
    second = await build()
    assert set(second.pending_message_ids) == {item.id for item in late}
    assert {item.id for item in late} <= {item.id for item in second.messages}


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

    outcome = await repo.commit_batch_outcome(
        child_user_id=user,
        chat_id=CHAT,
        target_version=5,
        assessment=_assessment(user, conn_id),
        processed_message_ids=[],
        analyzed_at=NOW,
    )
    status = outcome.status
    assessment_id = outcome.security_assessment_id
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


# --- late (out-of-order) arrivals in drained chats -------------------------------


async def test_ingest_out_of_order_message_schedules_drained_chat(
    session_factory, clean_db
):
    """A late (out-of-order) message in a fully drained chat must not strand:
    the version bumps and a schedule is (re)established so the chat becomes
    due, while the chat head (last_message_at) stays monotonic."""
    from echo_v2.persistence.chat_repositories import AnalysisTarget
    from echo_v2.persistence.postgres_chat import PostgresIngestionRepository
    from echo_v2.persistence.postgres_guard import (
        PostgresGuardChatStateRepository,
    )

    user = await insert_user(session_factory)
    conn_id = await _seed_connection(session_factory, user)
    messages = PostgresMessageRepository(session_factory)
    head = NOW - timedelta(minutes=10)
    saved = [
        _message(f"m{index}", user, conn_id, head + timedelta(minutes=index))
        for index in range(3)
    ]
    for item in saved:
        await messages.save(item)
    await messages.mark_guard_processed([item.id for item in saved], processed_at=NOW)
    # Fully drained: everything analyzed at the current version, no schedule.
    await _seed_chat_state(
        session_factory,
        user,
        conn_id,
        activity_version=3,
        next_analysis_at=None,
        last_analyzed_version=3,
    )

    late = _message("late", user, conn_id, NOW - timedelta(hours=2))
    inserted = await PostgresIngestionRepository(session_factory).ingest_if_new(
        message=late,
        direction=MessageDirection.INBOUND,
        observed_at=late.timestamp,
        next_analysis_at=late.timestamp + timedelta(minutes=5),
        connection_id=conn_id,
        analysis_target=AnalysisTarget.GUARD,
        guard_schedule_reason="fixed_parent_attention_quiet_period",
    )
    assert inserted

    state = await _fetch_state(session_factory, user)
    assert state.activity_version == 4
    assert state.last_analyzed_version == 3
    # The head is unchanged — out-of-order messages never move it.
    assert state.last_message_at == NOW
    assert state.next_analysis_at == late.timestamp + timedelta(minutes=5)
    assert state.pending_since == late.timestamp

    due = await PostgresGuardChatStateRepository(session_factory).list_due(
        datetime.now(timezone.utc)
    )
    assert [(item.child_user_id, item.chat_id) for item in due] == [(user, CHAT)]


async def test_state_upsert_out_of_order_message_keeps_existing_schedule(
    session_factory, clean_db
):
    """Out-of-order ingestion into a chat that already has a schedule keeps
    that schedule (the latecomer joins the already-scheduled run) while
    bumping the version so the pending work stays due-able."""
    from echo_v2.persistence.postgres_guard import (
        PostgresGuardChatStateRepository,
    )

    user = await insert_user(session_factory)
    conn_id = await _seed_connection(session_factory, user)
    await _seed_chat_state(session_factory, user, conn_id, activity_version=2)
    repository = PostgresGuardChatStateRepository(session_factory)

    late_at = NOW - timedelta(hours=2)
    await repository.upsert_on_message(
        child_user_id=user,
        chat_id=CHAT,
        observed_at=late_at,
        next_analysis_at=late_at + timedelta(minutes=5),
        pending_since=late_at,
        next_analysis_reason="fixed_parent_attention_quiet_period",
        connection_id=conn_id,
    )

    state = await _fetch_state(session_factory, user)
    assert state.activity_version == 3
    assert state.last_message_at == NOW  # head unchanged
    # The existing schedule is kept; a NULL one would be established.
    assert state.next_analysis_at == NOW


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


class _WrappedSession:
    """Delegates to a real AsyncSession; instruments acquire/unlock/invalidate."""

    def __init__(
        self,
        real,
        *,
        fail_unlock: bool,
        hang: asyncio.Event | None,
        cancel_acquire: bool = False,
    ):
        self._real = real
        self._fail_unlock = fail_unlock
        self._hang = hang
        self._cancel_acquire = cancel_acquire
        self.invalidated = False
        self.unlock_started = asyncio.Event()

    async def execute(self, statement, *args, **kwargs):
        if "pg_advisory_unlock" in str(statement):
            self.unlock_started.set()
            if self._hang is not None:
                await self._hang.wait()
            if self._fail_unlock:
                raise RuntimeError("unlock transport failure")
        result = await self._real.execute(statement, *args, **kwargs)
        if "pg_try_advisory_lock" in str(statement) and self._cancel_acquire:
            # The server granted the lock; cancellation arrives before the
            # application records the acquisition.
            raise asyncio.CancelledError()
        return result

    async def invalidate(self) -> None:
        self.invalidated = True
        await self._real.invalidate()

    async def close(self) -> None:
        await self._real.close()


def _wrapped_factory(
    session_factory,
    *,
    fail_unlock: bool,
    hang: asyncio.Event | None,
    cancel_acquire: bool = False,
):
    wrapped: list[_WrappedSession] = []

    def factory():
        real = session_factory()
        wrapper = _WrappedSession(
            real, fail_unlock=fail_unlock, hang=hang, cancel_acquire=cancel_acquire
        )
        wrapped.append(wrapper)
        return wrapper  # type: ignore[return-value]

    return factory, wrapped


async def _wait_for_wrapper(wrapped: list[_WrappedSession]) -> _WrappedSession:
    while not wrapped:
        await asyncio.sleep(0)
    return wrapped[0]


async def test_postgres_guard_chat_lock_invalidates_connection_on_unlock_failure(
    session_factory, clean_db
):
    """A failed unlock must invalidate the connection: without invalidation
    the pooled connection keeps holding the advisory lock forever and the
    chat can never be analyzed again."""
    factory, wrapped = _wrapped_factory(session_factory, fail_unlock=True, hang=None)
    lock = PostgresGuardChatLock(factory)  # type: ignore[arg-type]

    async with lock.try_acquire(child_user_id="child", chat_id=CHAT) as acquired:
        assert acquired is True

    assert wrapped[0].invalidated is True

    # The lock is genuinely free: a fresh connection can acquire it.
    async with PostgresGuardChatLock(session_factory).try_acquire(
        child_user_id="child", chat_id=CHAT
    ) as reacquired:
        assert reacquired is True


async def test_postgres_guard_chat_lock_invalidates_connection_on_cancelled_unlock(
    session_factory, clean_db
):
    """An interrupted (cancelled) unlock must also invalidate the connection
    and let the cancellation propagate."""
    hang = asyncio.Event()
    factory, wrapped = _wrapped_factory(session_factory, fail_unlock=False, hang=hang)
    lock = PostgresGuardChatLock(factory)  # type: ignore[arg-type]

    async def hold_lock() -> None:
        async with lock.try_acquire(child_user_id="child", chat_id=CHAT) as acquired:
            assert acquired is True

    task = asyncio.create_task(hold_lock())
    wrapper = await _wait_for_wrapper(wrapped)
    await wrapper.unlock_started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert wrapper.invalidated is True

    # The lock is genuinely free: a fresh connection can acquire it.
    async with PostgresGuardChatLock(session_factory).try_acquire(
        child_user_id="child", chat_id=CHAT
    ) as reacquired:
        assert reacquired is True


async def test_postgres_guard_chat_lock_invalidates_connection_on_cancelled_acquisition(
    session_factory, clean_db, engine
):
    """Cancellation between the server granting the advisory lock and the
    application recording the acquisition must invalidate the connection:
    otherwise the pooled connection keeps the session-scoped lock and the
    chat can never be analyzed again (fault-injection reproduction)."""
    from sqlalchemy import text

    from echo_v2.persistence.guard_chat_lock import _lock_key

    factory, wrapped = _wrapped_factory(
        session_factory, fail_unlock=False, hang=None, cancel_acquire=True
    )
    lock = PostgresGuardChatLock(factory)  # type: ignore[arg-type]

    with pytest.raises(asyncio.CancelledError):
        async with lock.try_acquire(child_user_id="child", chat_id=CHAT):
            pass  # pragma: no cover - acquisition is cancelled before the body

    assert wrapped[0].invalidated is True

    # No advisory lock survives anywhere (pg_locks is server-global, so
    # this also catches a lock held by a pooled connection). The 64-bit
    # key is stored split across classid/objid (both uint32).
    key = _lock_key("child", CHAT)
    async with engine.connect() as conn:
        held = await conn.execute(
            text(
                "SELECT count(*) FROM pg_locks "
                "WHERE locktype = 'advisory' "
                "AND classid = :classid AND objid = :objid"
            ),
            {"classid": key >> 32, "objid": key & 0xFFFFFFFF},
        )
        assert held.scalar_one() == 0

    # The lock is genuinely free: a fresh connection can acquire it.
    async with PostgresGuardChatLock(session_factory).try_acquire(
        child_user_id="child", chat_id=CHAT
    ) as reacquired:
        assert reacquired is True


async def test_concurrent_worker_holds_distinct_postgres_locks(
    session_factory, clean_db
):
    """Three real advisory locks remain held throughout overlapping chat work."""
    from tests.services.test_guard_simple_worker import (
        FakeProcessor,
        _concurrent_worker,
    )

    lock = PostgresGuardChatLock(session_factory)
    chat_ids = ["private@lid", "group@g.us", "other@lid"]
    entered = set()
    all_entered = asyncio.Event()
    release = asyncio.Event()

    class BlockingProcessor(FakeProcessor):
        async def process_with_context(self, **kwargs):
            entered.add(kwargs["chat_id"])
            if len(entered) == len(chat_ids):
                all_entered.set()
            await release.wait()
            return await super().process_with_context(**kwargs)

    worker, states, assessments = await _concurrent_worker(
        chat_ids, BlockingProcessor(), chat_lock=lock, analysis_concurrency=3
    )
    poll = asyncio.create_task(worker.run_once())
    try:
        await asyncio.wait_for(all_entered.wait(), timeout=10)
        # Independent DB sessions cannot take any of the active chat locks.
        for chat_id in chat_ids:
            async with lock.try_acquire(
                child_user_id="child", chat_id=chat_id
            ) as acquired:
                assert not acquired
    finally:
        release.set()
        await asyncio.wait_for(poll, timeout=10)
    assert sorted(a.chat_id for a in assessments.assessments) == sorted(chat_ids)
    for chat_id in chat_ids:
        state = await states.get("child", chat_id)
        assert state.last_analyzed_version == state.activity_version
        async with lock.try_acquire(child_user_id="child", chat_id=chat_id) as acquired:
            assert acquired


# --- edit-during-analysis fence (generic MESSAGE_EDIT support) ---------------


async def _seed_pending(
    session_factory, label: str, at: datetime
) -> tuple[str, str, str]:
    user = await insert_user(session_factory)
    conn_id = await _seed_connection(session_factory, user)
    messages = PostgresMessageRepository(session_factory)
    await messages.save(_message(label, user, conn_id, at))
    await _seed_chat_state(session_factory, user, conn_id, activity_version=1)
    return user, conn_id, label


async def _build_conversation(user: str, conn_id: str, messages, at: datetime):
    from echo_v2.services.guard_conversation import SimpleGuardConversationBuilder

    return await SimpleGuardConversationBuilder(messages).build(
        child_user_id=user,
        child_name="Shay",
        connection_id=conn_id,
        chat_id=CHAT,
        timezone_name="Asia/Jerusalem",
        as_of=at,
    )


async def test_edit_during_active_analysis_is_never_checkpointed(
    session_factory, clean_db
):
    """The concurrent-analysis race (review finding): an edit applied
    while an analysis batch is in flight must NEVER be checkpointed as
    analyzed by that (stale-content) analysis. The checkpoint's edit
    fence compares each pending message's CURRENT edited_at against the
    value the analysis read: a mid-flight edit fails the rowcount
    validation, the whole outcome rolls back, and the retry re-analyzes
    the EDITED content."""
    from echo_v2.persistence.postgres_chat import PostgresIngestionRepository

    user, conn_id, _ = await _seed_pending(
        session_factory, "benign original", NOW - timedelta(minutes=5)
    )
    messages = PostgresMessageRepository(session_factory)

    # 1. The analysis reads the window (old content, never edited).
    conversation = await _build_conversation(user, conn_id, messages, NOW)
    assert conversation.pending_message_ids
    observed = {message.id: message.edited_at for message in conversation.messages}
    assert all(value is None for value in observed.values())

    # 2. The edit arrives mid-analysis (the consumer applies it).
    edited_at = NOW + timedelta(seconds=5)
    ingestion = PostgresIngestionRepository(session_factory)
    target = await messages.list_pending_for_guard(user_id=user, chat_id=CHAT, limit=10)
    assert len(target) == 1
    status = await ingestion.apply_edit(
        connection_id=conn_id,
        provider_message_id=target[0].provider_message_id,
        text="edited into distressing content",
        edited_at=edited_at,
        next_analysis_at=edited_at + timedelta(minutes=5),
        analysis_target=AnalysisTarget.GUARD,
        guard_schedule_reason="message_edit_reanalysis",
        user_id=user,
        chat_id=CHAT,
    )
    assert status == "applied"

    # 3. The stale-content analysis commits with the OBSERVED (pre-edit)
    #    map: the fence rejects — nothing is checkpointed or persisted.
    repo = PostgresGuardSimpleAssessmentRepository(session_factory)
    with pytest.raises(GuardProcessingIntegrityError):
        await repo.commit_batch_outcome(
            child_user_id=user,
            chat_id=CHAT,
            target_version=1,
            assessment=_assessment(user, conn_id),
            processed_message_ids=list(conversation.pending_message_ids),
            observed_edited_at=observed,
            analyzed_at=NOW,
        )
    pending_after_reject = await messages.list_pending_for_guard(
        user_id=user, chat_id=CHAT, limit=10
    )
    assert len(pending_after_reject) == 1, "the edited message stays pending"

    # 4. The retry re-reads the EDITED content and commits cleanly.
    retry_conversation = await _build_conversation(user, conn_id, messages, NOW)
    assert retry_conversation.pending_message_ids == conversation.pending_message_ids
    retry_observed = {
        message.id: message.edited_at for message in retry_conversation.messages
    }
    assert retry_observed[target[0].id] == edited_at
    assert any(
        message.text == "edited into distressing content"
        for message in retry_conversation.messages
    )
    outcome = await repo.commit_batch_outcome(
        child_user_id=user,
        chat_id=CHAT,
        target_version=2,
        assessment=_assessment(user, conn_id),
        processed_message_ids=list(retry_conversation.pending_message_ids),
        observed_edited_at=retry_observed,
        analyzed_at=NOW,
    )
    assert outcome.status == "committed"
    assert (
        await messages.list_pending_for_guard(user_id=user, chat_id=CHAT, limit=10)
        == []
    ), "the edited content is checkpointed as analyzed"


async def test_normal_ingestion_during_active_analysis_is_unaffected(
    session_factory, clean_db
):
    """Control: a NEW message ingested while an analysis is in flight
    does not trip the edit fence (ingestion never touches edited_at) —
    the outcome commits exactly as before the generic edit support."""
    user, conn_id, _ = await _seed_pending(
        session_factory, "analyzed message", NOW - timedelta(minutes=5)
    )
    messages = PostgresMessageRepository(session_factory)
    conversation = await _build_conversation(user, conn_id, messages, NOW)
    observed = {message.id: message.edited_at for message in conversation.messages}

    # A new message lands mid-analysis (normal ingestion path).
    await messages.save(
        _message("new message", user, conn_id, NOW - timedelta(minutes=1))
    )

    repo = PostgresGuardSimpleAssessmentRepository(session_factory)
    outcome = await repo.commit_batch_outcome(
        child_user_id=user,
        chat_id=CHAT,
        target_version=1,
        assessment=_assessment(user, conn_id),
        processed_message_ids=list(conversation.pending_message_ids),
        observed_edited_at=observed,
        analyzed_at=NOW,
    )
    assert outcome.status == "committed"
    remaining = await messages.list_pending_for_guard(
        user_id=user, chat_id=CHAT, limit=10
    )
    assert [item.text for item in remaining] == ["new message"]


async def _seed_context_and_pending(
    session_factory,
) -> tuple[str, str, PostgresMessageRepository, Message]:
    """One already-processed CONTEXT message plus one pending message."""
    user, conn_id, _ = await _seed_pending(
        session_factory, "pending message", NOW - timedelta(minutes=5)
    )
    messages = PostgresMessageRepository(session_factory)
    context = _message("benign context", user, conn_id, NOW - timedelta(minutes=10))
    await messages.save(context)
    await messages.mark_guard_processed([context.id], processed_at=NOW)
    return user, conn_id, messages, context


async def _count_simple_assessments(session_factory, user: str) -> int:
    from sqlalchemy import text

    async with session_factory() as session:
        return int(
            (
                await session.execute(
                    text(
                        "SELECT count(*) FROM guard_simple_assessments "
                        "WHERE child_user_id = CAST(:user AS uuid)"
                    ),
                    {"user": user},
                )
            ).scalar_one()
        )


async def test_context_edit_during_active_analysis_rejects_outcome_atomically(
    session_factory, clean_db
):
    """The context fence (the gap PR #256 left): a PREVIOUSLY-PROCESSED
    message of the analyzer's window edited mid-flight makes the whole
    outcome obsolete. The commit raises the DISTINCT context-conflict
    error (an expected concurrency conflict, never a generic integrity
    failure) BEFORE anything persists — the transaction rolls back, no
    assessment row survives, the edited context message is pending again
    (never checkpointed by the stale analysis) — and the retry with the
    updated observed map commits cleanly."""
    from echo_v2.persistence.guard_simple_repositories import (
        GuardAnalysisContextConflictError,
    )
    from echo_v2.persistence.postgres_chat import PostgresIngestionRepository

    user, conn_id, messages, context = await _seed_context_and_pending(session_factory)
    conversation = await _build_conversation(user, conn_id, messages, NOW)
    observed = {message.id: message.edited_at for message in conversation.messages}
    assert context.id in observed, "the context message is part of the window"

    # The edit lands mid-analysis on the CONTEXT message.
    edited_at = NOW + timedelta(seconds=5)
    ingestion = PostgresIngestionRepository(session_factory)
    status = await ingestion.apply_edit(
        connection_id=conn_id,
        provider_message_id=context.provider_message_id,
        text="edited into distressing context",
        edited_at=edited_at,
        next_analysis_at=edited_at + timedelta(minutes=5),
        analysis_target=AnalysisTarget.GUARD,
        guard_schedule_reason="message_edit_reanalysis",
        user_id=user,
        chat_id=CHAT,
    )
    assert status == "applied"

    repo = PostgresGuardSimpleAssessmentRepository(session_factory)
    with pytest.raises(GuardAnalysisContextConflictError):
        await repo.commit_batch_outcome(
            child_user_id=user,
            chat_id=CHAT,
            target_version=1,
            assessment=_assessment(user, conn_id),
            processed_message_ids=list(conversation.pending_message_ids),
            observed_edited_at=observed,
            analyzed_at=NOW,
        )

    # Atomic rejection: NO assessment row survived the rollback.
    assert await _count_simple_assessments(session_factory, user) == 0
    # The edited context message was never checkpointed: it is pending again.
    pending_ids = {
        message.id
        for message in await messages.list_pending_for_guard(
            user_id=user, chat_id=CHAT, limit=10
        )
    }
    assert context.id in pending_ids

    # The retry re-reads the EDITED window (context now pending too) and
    # commits cleanly with the updated observed map.
    retry_conversation = await _build_conversation(user, conn_id, messages, NOW)
    retry_observed = {
        message.id: message.edited_at for message in retry_conversation.messages
    }
    assert retry_observed[context.id] == edited_at
    outcome = await repo.commit_batch_outcome(
        child_user_id=user,
        chat_id=CHAT,
        target_version=2,
        assessment=_assessment(user, conn_id),
        processed_message_ids=list(retry_conversation.pending_message_ids),
        observed_edited_at=retry_observed,
        analyzed_at=NOW,
    )
    assert outcome.status == "committed"
    assert (
        await messages.list_pending_for_guard(user_id=user, chat_id=CHAT, limit=10)
        == []
    )
    assert await _count_simple_assessments(session_factory, user) == 1


async def test_multiple_concurrent_edits_during_analysis_last_edit_wins(
    session_factory, clean_db
):
    """Two edits land while the analysis is in flight (a burst, e.g. a
    streaming bot): the fence trips on the FIRST commit attempt, and the
    retry observes the FINAL text and the newest revision — the
    ordering guard keeps the last edit the winner."""
    from echo_v2.persistence.guard_simple_repositories import (
        GuardAnalysisContextConflictError,
    )
    from echo_v2.persistence.postgres_chat import PostgresIngestionRepository

    user, conn_id, messages, context = await _seed_context_and_pending(session_factory)
    conversation = await _build_conversation(user, conn_id, messages, NOW)
    observed = {message.id: message.edited_at for message in conversation.messages}

    ingestion = PostgresIngestionRepository(session_factory)
    first_at = NOW + timedelta(seconds=5)
    second_at = NOW + timedelta(seconds=10)
    assert (
        await ingestion.apply_edit(
            connection_id=conn_id,
            provider_message_id=context.provider_message_id,
            text="first edit",
            edited_at=first_at,
            next_analysis_at=first_at,
            analysis_target=AnalysisTarget.GUARD,
            user_id=user,
            chat_id=CHAT,
        )
        == "applied"
    )
    assert (
        await ingestion.apply_edit(
            connection_id=conn_id,
            provider_message_id=context.provider_message_id,
            text="second and final edit",
            edited_at=second_at,
            next_analysis_at=second_at,
            analysis_target=AnalysisTarget.GUARD,
            user_id=user,
            chat_id=CHAT,
        )
        == "applied"
    )

    repo = PostgresGuardSimpleAssessmentRepository(session_factory)
    with pytest.raises(GuardAnalysisContextConflictError):
        await repo.commit_batch_outcome(
            child_user_id=user,
            chat_id=CHAT,
            target_version=1,
            assessment=_assessment(user, conn_id),
            processed_message_ids=list(conversation.pending_message_ids),
            observed_edited_at=observed,
            analyzed_at=NOW,
        )
    assert await _count_simple_assessments(session_factory, user) == 0

    retry_conversation = await _build_conversation(user, conn_id, messages, NOW)
    texts = {message.id: message.text for message in retry_conversation.messages}
    assert texts[context.id] == "second and final edit", "the last edit wins"
    retry_observed = {
        message.id: message.edited_at for message in retry_conversation.messages
    }
    assert retry_observed[context.id] == second_at
    outcome = await repo.commit_batch_outcome(
        child_user_id=user,
        chat_id=CHAT,
        target_version=3,
        assessment=_assessment(user, conn_id),
        processed_message_ids=list(retry_conversation.pending_message_ids),
        observed_edited_at=retry_observed,
        analyzed_at=NOW,
    )
    assert outcome.status == "committed"


async def test_media_deferral_outcome_also_fenced_against_context_edits(
    session_factory, clean_db
):
    """The fence guards EVERY persistence path, the media-deferral
    branch included: a deferrable (incomplete media evidence) outcome
    computed on pre-edit context is rejected atomically too — no
    deferred assessment row, no judge job, nothing."""
    from echo_v2.persistence.guard_simple_repositories import (
        GuardAnalysisContextConflictError,
    )
    from echo_v2.persistence.postgres_chat import PostgresIngestionRepository

    user, conn_id, messages, context = await _seed_context_and_pending(session_factory)
    conversation = await _build_conversation(user, conn_id, messages, NOW)
    observed = {message.id: message.edited_at for message in conversation.messages}

    edited_at = NOW + timedelta(seconds=5)
    ingestion = PostgresIngestionRepository(session_factory)
    assert (
        await ingestion.apply_edit(
            connection_id=conn_id,
            provider_message_id=context.provider_message_id,
            text="edited context",
            edited_at=edited_at,
            next_analysis_at=edited_at,
            analysis_target=AnalysisTarget.GUARD,
            user_id=user,
            chat_id=CHAT,
        )
        == "applied"
    )

    deferred_assessment = _assessment(user, conn_id)
    deferred_assessment.diagnostics.update(
        {
            "retryable_media_evidence": True,
            "next_media_retry_at": (NOW + timedelta(minutes=10)).isoformat(),
        }
    )
    repo = PostgresGuardSimpleAssessmentRepository(session_factory)
    with pytest.raises(GuardAnalysisContextConflictError):
        await repo.commit_batch_outcome(
            child_user_id=user,
            chat_id=CHAT,
            target_version=1,
            assessment=deferred_assessment,
            processed_message_ids=list(conversation.pending_message_ids),
            observed_edited_at=observed,
            analyzed_at=NOW,
        )
    assert await _count_simple_assessments(session_factory, user) == 0


async def test_edit_before_original_arrival_retries_durably_then_applies(
    session_factory, clean_db
):
    """An edit arriving BEFORE its original message is never dropped:
    the application reports ``missing`` (the durable retry path), and
    once the original lands the retry applies — on the real schema."""
    from echo_v2.persistence.postgres_chat import PostgresIngestionRepository

    user, conn_id, _ = await _seed_pending(
        session_factory, "unrelated pending", NOW - timedelta(minutes=5)
    )
    ingestion = PostgresIngestionRepository(session_factory)
    edit_at = NOW + timedelta(seconds=5)
    assert (
        await ingestion.apply_edit(
            connection_id=conn_id,
            provider_message_id="provider-late-original",
            text="edited late original",
            edited_at=edit_at,
            next_analysis_at=edit_at,
            analysis_target=AnalysisTarget.GUARD,
            user_id=user,
            chat_id=CHAT,
        )
        == "missing"
    )

    # The original arrives later; the retry applies the edit.
    late = _message("late original", user, conn_id, NOW - timedelta(minutes=1))
    late.provider_message_id = "provider-late-original"
    await PostgresMessageRepository(session_factory).save(late)
    assert (
        await ingestion.apply_edit(
            connection_id=conn_id,
            provider_message_id="provider-late-original",
            text="edited late original",
            edited_at=edit_at,
            next_analysis_at=edit_at,
            analysis_target=AnalysisTarget.GUARD,
            user_id=user,
            chat_id=CHAT,
        )
        == "applied"
    )
