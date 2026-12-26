"""Postgres-backed chat ingestion repositories.

Satisfies :class:`echo_v2.persistence.chat_repositories.MessageRepository`
and :class:`echo_v2.persistence.chat_repositories.ChatStateRepository`
against PostgreSQL via SQLAlchemy 2 async.

Session handling mirrors :class:`PostgresScheduledActionRepository`:
``session=None`` (default) → standalone mode; ``session=<shared>`` → UoW
mode where the enclosing unit of work owns the transaction boundary.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timezone
from types import TracebackType
from typing import Any, cast

from sqlalchemy import (
    CursorResult,
    and_,
    case,
    desc,
    func,
    or_,
    select,
    update,
)
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
)

from echo_v2.domain.chat import ChatState, Message
from echo_v2.domain.waiting_for_me import (
    AnalysisCommitOutcome,
    PreparedAnalysis,
    WaitingForMeActive,
    WaitingForMeDecision,
    WaitingForMeResult,
)
from echo_v2.persistence.chat_repositories import (
    AnalysisTarget,
    EditApplyStatus,
    MessageWindow,
    WaitingForMeResultEntry,
)
from echo_v2.persistence.orm import (
    ChatRow,
    GuardChatStateRow,
    MessageRow,
    WaitingForMeActiveRow,
    WaitingForMeResultRow,
)
from echo_v2.ports.whatsapp import MessageDirection, MessageSource

__all__ = [
    "PostgresAnalysisCommitRepository",
    "PostgresChatStateRepository",
    "PostgresIngestionRepository",
    "PostgresMessageRepository",
    "PostgresWaitingForMeActiveRepository",
    "PostgresWaitingForMeResultRepository",
]


def _boundary_filter(boundary: Message) -> Any:
    """Row-wise ``(timestamp, created_at, id) <= boundary`` predicate."""
    boundary_created_at = boundary.created_at or datetime.min.replace(
        tzinfo=timezone.utc
    )
    return or_(
        MessageRow.timestamp < boundary.timestamp,
        and_(
            MessageRow.timestamp == boundary.timestamp,
            or_(
                MessageRow.created_at < boundary_created_at,
                and_(
                    MessageRow.created_at == boundary_created_at,
                    MessageRow.id <= boundary.id,
                ),
            ),
        ),
    )


class _SessionContext:
    """Async context manager for session lifecycle.

    In standalone mode (owns=True), commits on clean exit and closes.
    In UoW mode (owns=False), does nothing — the UoW owns the transaction.
    """

    def __init__(self, session: AsyncSession, *, owns: bool) -> None:
        self._session = session
        self._owns = owns

    async def __aenter__(self) -> AsyncSession:
        return self._session

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        try:
            if self._owns:
                if exc_type is None:
                    await self._session.commit()
                else:
                    await self._session.rollback()
        finally:
            if self._owns:
                await self._session.close()


class PostgresMessageRepository:
    """PostgreSQL implementation of :class:`MessageRepository`.

    ``save()`` uses ``INSERT ... ON CONFLICT (connection_id,
    provider_message_id) DO NOTHING RETURNING id`` — returns ``True`` iff
    a row was inserted (first occurrence), ``False`` on duplicate.
    """

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        session: AsyncSession | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._shared_session = session

    def _session(self) -> _SessionContext:
        if self._shared_session is not None:
            return _SessionContext(self._shared_session, owns=False)
        return _SessionContext(self._session_factory(), owns=True)

    async def save(self, message: Message) -> bool:
        async with self._session() as session:
            stmt = (
                pg_insert(MessageRow)
                .values(
                    id=message.id,
                    user_id=message.user_id,
                    connection_id=message.connection_id,
                    chat_id=message.chat_id,
                    provider_message_id=message.provider_message_id,
                    direction=message.direction.value,
                    source=message.source.value if message.source is not None else None,
                    sender_id=message.sender_id,
                    sender_name=message.sender_name,
                    chat_name=message.chat_name,
                    timestamp=message.timestamp,
                    message_type=message.message_type,
                    text=message.text,
                    media_reference=message.media_reference,
                    media_download_url=message.media_download_url,
                    media_mime_type=message.media_mime_type,
                    media_file_name=message.media_file_name,
                    media_size=message.media_size,
                )
                .on_conflict_do_nothing(
                    index_elements=["connection_id", "provider_message_id"],
                )
                .returning(MessageRow.id)
            )
            result = await session.execute(stmt)
            inserted = result.scalar_one_or_none()
            return inserted is not None

    async def list_by_ids(
        self,
        *,
        user_id: str,
        chat_id: str,
        message_ids: set[str],
    ) -> list[Message]:
        if not message_ids:
            return []
        async with self._session() as session:
            stmt = (
                select(MessageRow)
                .where(
                    MessageRow.user_id == user_id,
                    MessageRow.chat_id == chat_id,
                    MessageRow.id.in_(message_ids),
                )
                .order_by(MessageRow.timestamp, MessageRow.created_at, MessageRow.id)
            )
            rows = (await session.execute(stmt)).scalars().all()
            return [self._row_to_domain(row) for row in rows]

    async def update_text(self, message_id: str, text: str) -> bool:
        """Update the ``text`` column of a message row.

        Used to set the transcript of an audio message after lazy
        transcription. Returns ``True`` if a row was updated.
        """
        from sqlalchemy import update

        async with self._session() as session:
            stmt = (
                update(MessageRow).where(MessageRow.id == message_id).values(text=text)
            )
            result = cast(CursorResult[Any], await session.execute(stmt))
            await session.commit()
            return result.rowcount > 0

    async def list_for_analysis(
        self,
        *,
        user_id: str,
        chat_id: str,
        context_messages: int = 5,
        max_no_outbound: int = 20,
    ) -> list[Message]:
        """Load messages relevant for chat analysis.

        Uses ``ROW_NUMBER() OVER (ORDER BY timestamp, created_at, id)`` for
        deterministic ordering even when messages share a timestamp.

        Finds the last outbound message. Returns all messages after it
        (the inbound burst) plus ``context_messages`` messages before it
        for context. The last outbound is included in the window.

        If no outbound exists, returns the last ``max_no_outbound`` messages.
        """
        async with self._session() as session:
            # Build a CTE with row numbers for deterministic ordering.
            ordered = (
                select(
                    MessageRow.id,
                    MessageRow.direction,
                    func.row_number()
                    .over(
                        order_by=(
                            MessageRow.timestamp,
                            MessageRow.created_at,
                            MessageRow.id,
                        )
                    )
                    .label("rn"),
                )
                .where(
                    MessageRow.user_id == user_id,
                    MessageRow.chat_id == chat_id,
                )
                .cte("ordered")
            )

            # Find the row number of the last outbound message.
            last_outbound_rn = (
                select(ordered.c.rn)
                .where(ordered.c.direction == MessageDirection.OUTBOUND.value)
                .order_by(desc(ordered.c.rn))
                .limit(1)
            )
            outbound_rn = (await session.execute(last_outbound_rn)).scalar_one_or_none()

            if outbound_rn is None:
                # No outbound — return last max_no_outbound messages.
                max_rn = select(func.max(ordered.c.rn)).select_from(ordered)
                total = (await session.execute(max_rn)).scalar_one()
                if total is None:
                    return []
                start_rn = max(1, total - max_no_outbound + 1)
                stmt = (
                    select(MessageRow)
                    .join(ordered, MessageRow.id == ordered.c.id)
                    .where(ordered.c.rn >= start_rn)
                    .order_by(
                        MessageRow.timestamp,
                        MessageRow.created_at,
                        MessageRow.id,
                    )
                )
            else:
                # Include context_messages before the outbound + the outbound
                # + everything after it.
                start_rn = max(1, outbound_rn - context_messages)
                stmt = (
                    select(MessageRow)
                    .join(ordered, MessageRow.id == ordered.c.id)
                    .where(ordered.c.rn >= start_rn)
                    .order_by(
                        MessageRow.timestamp,
                        MessageRow.created_at,
                        MessageRow.id,
                    )
                )

            rows = (await session.execute(stmt)).scalars().all()
            return [self._row_to_domain(r) for r in rows]

    async def list_pseudonymized_context(
        self,
        *,
        user_id: str,
        chat_id: str,
        before: datetime,
        limit: int = 10,
    ) -> list[Message]:
        """The latest stable-mode (pseudonymized) context messages, chronological.

        Stable-pseudonymized ingestion context: persisted messages of the
        chat at or before ``before`` whose inbound senders carry the P
        identifier contract (legacy-era raw display names are never
        context — they would leak raw names into the model input and can
        never be re-transformed) and whose text is non-empty. The
        monitored child's outbound messages are included regardless of
        the sender label (child attribution is direction-derived).
        """
        async with self._session() as session:
            stmt = (
                select(MessageRow)
                .where(
                    MessageRow.user_id == user_id,
                    MessageRow.chat_id == chat_id,
                    MessageRow.timestamp <= before,
                    MessageRow.text.isnot(None),
                    MessageRow.text != "",
                    or_(
                        MessageRow.direction == MessageDirection.OUTBOUND.value,
                        MessageRow.sender_name.op("~")("^P[1-9][0-9]{0,3}$"),
                    ),
                )
                .order_by(
                    desc(MessageRow.timestamp),
                    desc(MessageRow.created_at),
                    desc(MessageRow.id),
                )
                .limit(max(0, limit))
            )
            rows = (await session.execute(stmt)).scalars().all()
            return [self._row_to_domain(row) for row in reversed(rows)]

    async def existing_stable_message_ids(
        self,
        *,
        connection_id: str,
        chat_id: str,
        provider_message_ids: Sequence[str],
    ) -> set[str]:
        """The subset of ids already durably committed for this chat.

        Stable-pseudonymized ingestion fast path (see the protocol doc):
        the chat id is the stable-contract discriminator — a legacy-era
        row (raw chat JID) never matches the opaque pseudonymized id.
        """
        if not provider_message_ids:
            return set()
        async with self._session() as session:
            stmt = select(MessageRow.provider_message_id).where(
                MessageRow.connection_id == connection_id,
                MessageRow.chat_id == chat_id,
                MessageRow.provider_message_id.in_(provider_message_ids),
            )
            return set((await session.execute(stmt)).scalars().all())

    async def get_latest_inbound(
        self,
        *,
        user_id: str,
        chat_id: str,
    ) -> Message | None:
        async with self._session() as session:
            stmt = (
                select(MessageRow)
                .where(
                    MessageRow.user_id == user_id,
                    MessageRow.chat_id == chat_id,
                    MessageRow.direction == MessageDirection.INBOUND.value,
                )
                .order_by(
                    desc(MessageRow.timestamp),
                    desc(MessageRow.created_at),
                    desc(MessageRow.id),
                )
                .limit(1)
            )
            row = (await session.execute(stmt)).scalar_one_or_none()
            if row is None:
                return None
            return self._row_to_domain(row)

    async def list_recent_for_chat(
        self,
        *,
        user_id: str,
        chat_id: str,
        limit: int = 8,
    ) -> list[Message]:
        async with self._session() as session:
            stmt = (
                select(MessageRow)
                .where(
                    MessageRow.user_id == user_id,
                    MessageRow.chat_id == chat_id,
                )
                .order_by(
                    desc(MessageRow.timestamp),
                    desc(MessageRow.created_at),
                    desc(MessageRow.id),
                )
                .limit(max(0, limit))
            )
            rows = (await session.execute(stmt)).scalars().all()
            return [self._row_to_domain(row) for row in reversed(rows)]

    async def list_for_chat_window(
        self,
        *,
        user_id: str,
        chat_id: str,
        since: datetime,
        until: datetime,
        limit: int = 100,
        boundary: Message | None = None,
    ) -> MessageWindow:
        bounded_limit = max(0, limit)
        async with self._session() as session:
            filters = [
                MessageRow.user_id == user_id,
                MessageRow.chat_id == chat_id,
                MessageRow.timestamp >= since,
                MessageRow.timestamp < until,
            ]
            if boundary is not None:
                filters.append(_boundary_filter(boundary))
            total = int(
                (
                    await session.execute(
                        select(func.count()).select_from(MessageRow).where(*filters)
                    )
                ).scalar_one()
            )
            connection_ids = tuple(
                sorted(
                    str(value)
                    for value in (
                        await session.execute(
                            select(MessageRow.connection_id).where(*filters).distinct()
                        )
                    )
                    .scalars()
                    .all()
                )
            )
            unknown_sender_count = int(
                (
                    await session.execute(
                        select(func.count())
                        .select_from(MessageRow)
                        .where(
                            *filters,
                            MessageRow.direction == MessageDirection.INBOUND.value,
                            MessageRow.sender_id.is_(None),
                        )
                    )
                ).scalar_one()
            )
            if bounded_limit == 0:
                return MessageWindow(
                    messages=(),
                    omitted_message_count=total,
                    connection_ids=connection_ids,
                    unknown_sender_count=unknown_sender_count,
                )
            stmt = (
                select(MessageRow)
                .where(*filters)
                .order_by(
                    desc(MessageRow.timestamp),
                    desc(MessageRow.created_at),
                    desc(MessageRow.id),
                )
                .limit(bounded_limit)
            )
            rows = (await session.execute(stmt)).scalars().all()
            return MessageWindow(
                messages=tuple(self._row_to_domain(row) for row in reversed(rows)),
                omitted_message_count=max(0, total - bounded_limit),
                connection_ids=connection_ids,
                unknown_sender_count=unknown_sender_count,
            )

    async def list_pending_for_guard(
        self,
        *,
        user_id: str,
        chat_id: str,
        limit: int,
    ) -> list[Message]:
        if limit <= 0:
            return []
        async with self._session() as session:
            stmt = (
                select(MessageRow)
                .where(
                    MessageRow.user_id == user_id,
                    MessageRow.chat_id == chat_id,
                    MessageRow.guard_processed_at.is_(None),
                )
                .order_by(
                    MessageRow.timestamp,
                    MessageRow.created_at,
                    MessageRow.id,
                )
                .limit(limit)
            )
            rows = (await session.execute(stmt)).scalars().all()
            return [self._row_to_domain(row) for row in rows]

    async def count_pending_for_guard(self, *, user_id: str, chat_id: str) -> int:
        async with self._session() as session:
            return int(
                (
                    await session.execute(
                        select(func.count())
                        .select_from(MessageRow)
                        .where(
                            MessageRow.user_id == user_id,
                            MessageRow.chat_id == chat_id,
                            MessageRow.guard_processed_at.is_(None),
                        )
                    )
                ).scalar_one()
            )

    async def mark_guard_processed(
        self, message_ids: list[str], *, processed_at: datetime
    ) -> int:
        if not message_ids:
            return 0
        async with self._session() as session:
            result = cast(
                CursorResult[Any],
                await session.execute(
                    update(MessageRow)
                    .where(
                        MessageRow.id.in_(message_ids),
                        MessageRow.guard_processed_at.is_(None),
                    )
                    .values(guard_processed_at=processed_at)
                ),
            )
            await session.commit()
            return result.rowcount

    @staticmethod
    def _row_to_domain(row: MessageRow) -> Message:
        return Message(
            id=str(row.id),
            user_id=str(row.user_id),
            connection_id=str(row.connection_id),
            chat_id=row.chat_id,
            provider_message_id=row.provider_message_id,
            direction=MessageDirection(row.direction),
            source=MessageSource(row.source) if row.source is not None else None,
            sender_id=row.sender_id,
            sender_name=row.sender_name,
            chat_name=row.chat_name,
            timestamp=row.timestamp,
            message_type=row.message_type,
            text=row.text,
            media_reference=row.media_reference,
            media_download_url=row.media_download_url,
            media_mime_type=row.media_mime_type,
            media_file_name=row.media_file_name,
            media_size=row.media_size,
            created_at=row.created_at,
            edited_at=row.edited_at,
        )


class PostgresChatStateRepository:
    """PostgreSQL implementation of :class:`ChatStateRepository`.

    ``upsert_on_message`` atomically increments ``activity_version`` and
    stores the ``next_analysis_at`` value computed by the service. The repo
    is a thin persistence layer — business logic (computing
    ``next_analysis_at``, filtering chats) lives in :class:`ChatIngestionService`.

    ``mark_processed`` is conditional on ``activity_version = target_version``
    — it only succeeds if the version hasn't changed during processing.
    """

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        session: AsyncSession | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._shared_session = session

    def _session(self) -> _SessionContext:
        if self._shared_session is not None:
            return _SessionContext(self._shared_session, owns=False)
        return _SessionContext(self._session_factory(), owns=True)

    async def get(self, user_id: str, chat_id: str) -> ChatState | None:
        async with self._session() as session:
            stmt = select(ChatRow).where(
                ChatRow.user_id == user_id,
                ChatRow.chat_id == chat_id,
            )
            row = (await session.execute(stmt)).scalar_one_or_none()
            return self._row_to_domain(row) if row else None

    async def upsert_on_message(
        self,
        *,
        user_id: str,
        chat_id: str,
        direction: MessageDirection,
        observed_at: datetime,
        next_analysis_at: datetime | None,
        chat_name: str | None = None,
    ) -> ChatState:
        async with self._session() as session:
            stmt = (
                pg_insert(ChatRow)
                .values(
                    user_id=user_id,
                    chat_id=chat_id,
                    activity_version=1,
                    last_message_at=observed_at,
                    last_direction=direction.value,
                    next_analysis_at=next_analysis_at,
                    last_processed_version=0,
                    chat_name=chat_name,
                )
                .on_conflict_do_update(
                    index_elements=["user_id", "chat_id"],
                    set_={
                        "activity_version": ChatRow.activity_version + 1,
                        "last_message_at": observed_at,
                        "last_direction": direction.value,
                        "next_analysis_at": next_analysis_at,
                        "updated_at": datetime.now(timezone.utc),
                        **({"chat_name": chat_name} if chat_name else {}),
                    },
                    where=ChatRow.last_message_at <= observed_at,
                )
                .returning(ChatRow)
            )
            row = (await session.execute(stmt)).scalar_one_or_none()
            if row is None:
                row = (
                    await session.execute(
                        select(ChatRow).where(
                            ChatRow.user_id == user_id,
                            ChatRow.chat_id == chat_id,
                        )
                    )
                ).scalar_one()
            return self._row_to_domain(row)

    async def list_due(self, now: datetime, *, limit: int = 20) -> list[ChatState]:
        async with self._session() as session:
            stmt = (
                select(ChatRow)
                .where(
                    ChatRow.next_analysis_at.is_not(None),
                    ChatRow.next_analysis_at <= now,
                    ChatRow.activity_version > ChatRow.last_processed_version,
                )
                .order_by(ChatRow.next_analysis_at)
                .limit(limit)
            )
            rows = (await session.execute(stmt)).scalars().all()
            return [self._row_to_domain(r) for r in rows]

    async def list_all_for_user(self, *, user_id: str) -> list[ChatState]:
        async with self._session() as session:
            stmt = (
                select(ChatRow)
                .where(ChatRow.user_id == user_id)
                .order_by(ChatRow.last_message_at.desc())
            )
            rows = (await session.execute(stmt)).scalars().all()
            return [self._row_to_domain(r) for r in rows]

    async def mark_processed(
        self,
        user_id: str,
        chat_id: str,
        target_version: int,
    ) -> bool:
        async with self._session() as session:
            stmt = (
                update(ChatRow)
                .where(
                    ChatRow.user_id == user_id,
                    ChatRow.chat_id == chat_id,
                    ChatRow.activity_version == target_version,
                )
                .values(
                    last_processed_version=target_version,
                    next_analysis_at=None,
                    updated_at=datetime.now(timezone.utc),
                )
            )
            result = cast(CursorResult[Any], await session.execute(stmt))
            return result.rowcount > 0

    async def set_chat_names(self, user_id: str, names: dict[str, str]) -> int:
        """Bulk-set display names on existing rows (chat metadata sync).

        Only rows that already exist are updated — the metadata sync never
        creates chat state (message ingestion owns row creation). A
        non-empty name replaces whatever is stored (rename refresh);
        scheduling columns (``activity_version``, ``next_analysis_at``) are
        untouched. Returns the number of updated rows.
        """
        if not names:
            return 0
        now = datetime.now(timezone.utc)
        total = 0
        async with self._session() as session:
            for chat_id, name in names.items():
                stmt = (
                    update(ChatRow)
                    .where(ChatRow.user_id == user_id, ChatRow.chat_id == chat_id)
                    .values(chat_name=name, updated_at=now)
                )
                result = cast(CursorResult[Any], await session.execute(stmt))
                total += result.rowcount or 0
        return total

    async def list_users_with_unnamed_group_chats(self) -> list[str]:
        """Users with at least one group/newsletter chat lacking a name."""
        async with self._session() as session:
            rows = await session.execute(
                select(ChatRow.user_id)
                .where(
                    or_(
                        ChatRow.chat_id.endswith("@g.us"),
                        ChatRow.chat_id.endswith("@newsletter"),
                    ),
                    or_(
                        ChatRow.chat_name.is_(None),
                        ChatRow.chat_name == "",
                    ),
                )
                .distinct()
            )
            return [str(row[0]) for row in rows]

    @staticmethod
    def _row_to_domain(row: ChatRow) -> ChatState:
        return ChatState(
            user_id=str(row.user_id),
            chat_id=row.chat_id,
            activity_version=row.activity_version,
            last_message_at=row.last_message_at,
            last_direction=MessageDirection(row.last_direction),
            next_analysis_at=row.next_analysis_at,
            last_processed_version=row.last_processed_version,
            chat_name=row.chat_name,
        )


# --- PostgresWaitingForMeResultRepository -----------------------------------


class PostgresWaitingForMeResultRepository:
    """PostgreSQL implementation of :class:`WaitingForMeResultRepository`.

    Stores one immutable row per analysis run. ``save`` is a simple INSERT
    — no dedup, no upsert. If the worker reprocesses the same version
    (e.g. after a crash), a new row is created with a new ``id`` and
    ``created_at``.
    """

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        session: AsyncSession | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._shared_session = session

    def _session(self) -> _SessionContext:
        if self._shared_session is not None:
            return _SessionContext(self._shared_session, owns=False)
        return _SessionContext(self._session_factory(), owns=True)

    async def save(
        self,
        *,
        user_id: str,
        chat_id: str,
        result: WaitingForMeResult,
    ) -> str:
        async with self._session() as session:
            stmt = (
                pg_insert(WaitingForMeResultRow)
                .values(
                    user_id=user_id,
                    chat_id=chat_id,
                    target_version=result.target_version,
                    decision=result.decision.value,
                    next_owner=result.next_owner.value if result.next_owner else None,
                    open_obligation=result.open_obligation,
                    confidence=result.confidence,
                    reason=result.reason,
                    summary=result.summary,
                    conversation_snapshot=result.conversation_snapshot,
                    model=result.model,
                    prompt_version=result.prompt_version,
                    analyzer_version=result.analyzer_version,
                )
                .returning(WaitingForMeResultRow.id)
            )
            row_id = (await session.execute(stmt)).scalar_one()
            return str(row_id)

    async def get_by_id(self, result_id: str) -> WaitingForMeResult | None:
        """Fetch a single result by its row ID. Returns ``None`` if not found."""
        async with self._session() as session:
            stmt = select(WaitingForMeResultRow).where(
                WaitingForMeResultRow.id == result_id
            )
            row = (await session.execute(stmt)).scalars().first()
            if row is None:
                return None
            return self._row_to_domain(row)

    async def list_recent(
        self,
        *,
        user_id: str,
        chat_id: str,
        limit: int = 10,
    ) -> list[WaitingForMeResult]:
        async with self._session() as session:
            stmt = (
                select(WaitingForMeResultRow)
                .where(
                    WaitingForMeResultRow.user_id == user_id,
                    WaitingForMeResultRow.chat_id == chat_id,
                )
                .order_by(desc(WaitingForMeResultRow.created_at))
                .limit(limit)
            )
            rows = (await session.execute(stmt)).scalars().all()
            return [self._row_to_domain(r) for r in rows]

    async def list_all_for_user(
        self,
        *,
        user_id: str,
        limit: int = 500,
    ) -> list[WaitingForMeResultEntry]:
        async with self._session() as session:
            stmt = (
                select(WaitingForMeResultRow)
                .where(WaitingForMeResultRow.user_id == user_id)
                .order_by(desc(WaitingForMeResultRow.created_at))
                .limit(limit)
            )
            rows = (await session.execute(stmt)).scalars().all()
            return [
                WaitingForMeResultEntry(
                    id=str(r.id),
                    chat_id=r.chat_id,
                    created_at=r.created_at,
                    result=self._row_to_domain(r),
                )
                for r in rows
            ]

    @staticmethod
    def _row_to_domain(row: WaitingForMeResultRow) -> WaitingForMeResult:
        from echo_v2.domain.waiting_for_me import NextOwner

        next_owner = None
        if row.next_owner:
            try:
                next_owner = NextOwner(row.next_owner)
            except ValueError:
                next_owner = None
        return WaitingForMeResult(
            decision=WaitingForMeDecision(row.decision),
            next_owner=next_owner,
            open_obligation=row.open_obligation,
            confidence=row.confidence,
            reason=row.reason,
            summary=row.summary,
            target_version=row.target_version,
            conversation_snapshot=row.conversation_snapshot,
            model=row.model,
            prompt_version=row.prompt_version,
            analyzer_version=row.analyzer_version,
        )


# --- PostgresIngestionRepository --------------------------------------------


class PostgresIngestionRepository:
    """PostgreSQL implementation of :class:`IngestionRepository`.

    Inserts a message and upserts the chat state in a single transaction.
    If the message is a duplicate (ON CONFLICT DO NOTHING returns nothing),
    the chat state is NOT touched and the transaction rolls back with no
    side effects. If the message is new, the chat state is upserted
    (``activity_version`` incremented) and both are committed together.

    This eliminates the crash boundary between ``MessageRepository.save``
    and ``ChatStateRepository.upsert_on_message`` that existed when they
    were called as separate standalone transactions.
    """

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        self._session_factory = session_factory

    async def ingest_if_new(
        self,
        *,
        message: Message,
        direction: MessageDirection,
        observed_at: datetime,
        next_analysis_at: datetime | None,
        chat_name: str | None = None,
        connection_id: str | None = None,
        analysis_target: AnalysisTarget = AnalysisTarget.WFM,
        guard_schedule_reason: str | None = None,
    ) -> bool:
        async with self._session_factory() as session:
            try:
                # 1. Insert message (ON CONFLICT DO NOTHING).
                msg_stmt = (
                    pg_insert(MessageRow)
                    .values(
                        id=message.id,
                        user_id=message.user_id,
                        connection_id=message.connection_id,
                        chat_id=message.chat_id,
                        provider_message_id=message.provider_message_id,
                        direction=message.direction.value,
                        source=message.source.value
                        if message.source is not None
                        else None,
                        sender_id=message.sender_id,
                        sender_name=message.sender_name,
                        chat_name=message.chat_name,
                        timestamp=message.timestamp,
                        message_type=message.message_type,
                        text=message.text,
                        media_reference=message.media_reference,
                        media_download_url=message.media_download_url,
                        media_mime_type=message.media_mime_type,
                        media_file_name=message.media_file_name,
                        media_size=message.media_size,
                    )
                    .on_conflict_do_nothing(
                        index_elements=["connection_id", "provider_message_id"],
                    )
                    .returning(MessageRow.id)
                )
                result = await session.execute(msg_stmt)
                if result.scalar_one_or_none() is None:
                    # Duplicate message — no chat state update.
                    await session.rollback()
                    return False

                # 2. Update exactly one analysis queue.
                if analysis_target == AnalysisTarget.WFM:
                    queue_stmt = (
                        pg_insert(ChatRow)
                        .values(
                            user_id=message.user_id,
                            chat_id=message.chat_id,
                            activity_version=1,
                            last_message_at=observed_at,
                            last_direction=direction.value,
                            next_analysis_at=next_analysis_at,
                            last_processed_version=0,
                            chat_name=chat_name,
                        )
                        .on_conflict_do_update(
                            index_elements=["user_id", "chat_id"],
                            set_={
                                "activity_version": ChatRow.activity_version + 1,
                                "last_message_at": observed_at,
                                "last_direction": direction.value,
                                "next_analysis_at": next_analysis_at,
                                "updated_at": datetime.now(timezone.utc),
                                **({"chat_name": chat_name} if chat_name else {}),
                            },
                            where=ChatRow.last_message_at <= observed_at,
                        )
                    )
                elif analysis_target == AnalysisTarget.GUARD:
                    if next_analysis_at is None:
                        raise ValueError("Guard ingestion requires a schedule")
                    # Late (out-of-order) messages never move the chat head,
                    # but they are still pending: every newly ingested message
                    # bumps the version and (re)establishes a schedule when
                    # none exists, so a drained chat can never strand them
                    # unscheduled. For in-order messages COALESCE(existing,
                    # new) equals the previous LEAST(existing, new) because
                    # existing schedules are always <= the new one.
                    queue_stmt = (
                        pg_insert(GuardChatStateRow)
                        .values(
                            child_user_id=message.user_id,
                            chat_id=message.chat_id,
                            activity_version=1,
                            last_message_at=observed_at,
                            last_analyzed_version=0,
                            last_decision="none",
                            pending_since=observed_at,
                            next_analysis_at=next_analysis_at,
                            next_analysis_reason=guard_schedule_reason,
                            connection_id=connection_id or message.connection_id,
                            chat_name=chat_name,
                            is_group=message.chat_id.endswith("@g.us"),
                        )
                        .on_conflict_do_update(
                            index_elements=["child_user_id", "chat_id"],
                            set_={
                                "activity_version": GuardChatStateRow.activity_version
                                + 1,
                                "last_message_at": case(
                                    (
                                        GuardChatStateRow.last_message_at
                                        <= observed_at,
                                        observed_at,
                                    ),
                                    else_=GuardChatStateRow.last_message_at,
                                ),
                                "pending_since": func.coalesce(
                                    GuardChatStateRow.pending_since, observed_at
                                ),
                                "next_analysis_at": func.coalesce(
                                    GuardChatStateRow.next_analysis_at, next_analysis_at
                                ),
                                "next_analysis_reason": func.coalesce(
                                    GuardChatStateRow.next_analysis_reason,
                                    guard_schedule_reason,
                                ),
                                "updated_at": datetime.now(timezone.utc),
                                **({"chat_name": chat_name} if chat_name else {}),
                                "connection_id": connection_id or message.connection_id,
                                "is_group": message.chat_id.endswith("@g.us"),
                            },
                        )
                    )
                else:
                    queue_stmt = None
                if queue_stmt is not None:
                    await session.execute(queue_stmt)

                await session.commit()
                return True
            except Exception:
                await session.rollback()
                raise

    async def apply_edit(
        self,
        *,
        connection_id: str,
        provider_message_id: str,
        text: str,
        edited_at: datetime,
        next_analysis_at: datetime | None,
        analysis_target: AnalysisTarget = AnalysisTarget.WFM,
        guard_schedule_reason: str | None = None,
        user_id: str | None = None,
        chat_id: str | None = None,
    ) -> EditApplyStatus:
        """Apply a ``MESSAGE_EDIT`` to its target, atomically.

        One transaction mirrors :meth:`ingest_if_new` minus the insert:
        the GUARDED text update, the target's guard-processed marker is
        cleared (the edited message re-enters the pending analysis
        batch) and the selected analysis queue is re-armed
        (``activity_version`` incremented, ``next_analysis_at``
        scheduled). Ordering, idempotency and scoping:

        - ``edited_at`` is the monotonic ordering key: an edit wins
          only when it is STRICTLY newer (``edited_at < :ts``) — an
          older OR equal-timestamp edit is a ``stale`` no-op, so an
          out-of-order edit never regresses a newer edit's final text
          and an identical redelivery never triggers reanalysis.
        - The target is scoped to (user, chat, connection,
          provider_message_id) — an edit can never modify a message of
          another chat.
        - Lock ordering (deadlock safety): the chat-state row is
          locked FIRST, then the message row — the same order the
          analysis checkpoint takes (``_advance_checkpoint_in_session``
          locks the state row before updating messages).

        Returns ``"applied"``, ``"stale"`` (an equal-or-newer edit
        already won, or an identical redelivery — a completed no-op)
        or ``"missing"`` (the target is not persisted in this chat yet
        — the caller retries durably).
        """
        from sqlalchemy import func, or_, select, update

        async with self._session_factory() as session:
            try:
                # Deadlock-safe ordering: take the chat-state row lock
                # before touching the message row (the checkpoint takes
                # the same order). A missing state row cannot contend.
                if analysis_target == AnalysisTarget.GUARD and user_id and chat_id:
                    await session.execute(
                        select(GuardChatStateRow)
                        .where(
                            GuardChatStateRow.child_user_id == user_id,
                            GuardChatStateRow.chat_id == chat_id,
                        )
                        .with_for_update()
                    )
                elif analysis_target == AnalysisTarget.WFM and user_id and chat_id:
                    await session.execute(
                        select(ChatRow)
                        .where(
                            ChatRow.user_id == user_id,
                            ChatRow.chat_id == chat_id,
                        )
                        .with_for_update()
                    )
                target_scope = [
                    MessageRow.connection_id == connection_id,
                    MessageRow.provider_message_id == provider_message_id,
                ]
                if chat_id is not None:
                    target_scope.append(MessageRow.chat_id == chat_id)
                if user_id is not None:
                    target_scope.append(MessageRow.user_id == user_id)
                guarded = (
                    update(MessageRow)
                    .where(
                        *target_scope,
                        or_(
                            MessageRow.edited_at.is_(None),
                            MessageRow.edited_at < edited_at,
                        ),
                    )
                    .values(
                        text=text,
                        edited_at=edited_at,
                        guard_processed_at=None,
                    )
                    .returning(
                        MessageRow.id,
                        MessageRow.user_id,
                        MessageRow.chat_id,
                        MessageRow.direction,
                    )
                )
                row = (await session.execute(guarded)).mappings().first()
                if row is None:
                    # Distinguish a stale edit (the target exists in this
                    # chat but an equal-or-newer edit already applied)
                    # from a missing target — the caller retries only the
                    # latter.
                    exists = (
                        await session.execute(
                            select(func.count())
                            .select_from(MessageRow)
                            .where(*target_scope)
                        )
                    ).scalar_one()
                    await session.rollback()
                    return "stale" if exists else "missing"
                user_id = row["user_id"]
                chat_id = row["chat_id"]
                if analysis_target == AnalysisTarget.GUARD:
                    queue_stmt = (
                        pg_insert(GuardChatStateRow)
                        .values(
                            child_user_id=user_id,
                            chat_id=chat_id,
                            activity_version=1,
                            last_message_at=edited_at,
                            last_analyzed_version=0,
                            last_decision="none",
                            pending_since=edited_at,
                            next_analysis_at=next_analysis_at or edited_at,
                            next_analysis_reason=guard_schedule_reason,
                            connection_id=connection_id,
                            is_group=chat_id.endswith("@g.us"),
                        )
                        .on_conflict_do_update(
                            index_elements=["child_user_id", "chat_id"],
                            set_={
                                "activity_version": GuardChatStateRow.activity_version
                                + 1,
                                "last_message_at": case(
                                    (
                                        GuardChatStateRow.last_message_at <= edited_at,
                                        edited_at,
                                    ),
                                    else_=GuardChatStateRow.last_message_at,
                                ),
                                "pending_since": func.coalesce(
                                    GuardChatStateRow.pending_since, edited_at
                                ),
                                "next_analysis_at": func.coalesce(
                                    GuardChatStateRow.next_analysis_at,
                                    next_analysis_at or edited_at,
                                ),
                                "next_analysis_reason": func.coalesce(
                                    GuardChatStateRow.next_analysis_reason,
                                    guard_schedule_reason,
                                ),
                                "updated_at": datetime.now(timezone.utc),
                                "connection_id": connection_id,
                                "is_group": chat_id.endswith("@g.us"),
                            },
                        )
                    )
                else:
                    queue_stmt = (
                        pg_insert(ChatRow)
                        .values(
                            user_id=user_id,
                            chat_id=chat_id,
                            activity_version=1,
                            last_message_at=edited_at,
                            last_processed_version=0,
                            last_direction=row["direction"],
                            next_analysis_at=next_analysis_at,
                        )
                        .on_conflict_do_update(
                            index_elements=["user_id", "chat_id"],
                            set_={
                                "activity_version": ChatRow.activity_version + 1,
                                "last_message_at": case(
                                    (ChatRow.last_message_at <= edited_at, edited_at),
                                    else_=ChatRow.last_message_at,
                                ),
                                "last_direction": row["direction"],
                                "next_analysis_at": func.coalesce(
                                    ChatRow.next_analysis_at, next_analysis_at
                                ),
                                "updated_at": datetime.now(timezone.utc),
                            },
                        )
                    )
                await session.execute(queue_stmt)
                await session.commit()
                return "applied"
            except Exception:
                await session.rollback()
                raise


# --- PostgresWaitingForMeActiveRepository -----------------------------------


class PostgresWaitingForMeActiveRepository:
    """PostgreSQL implementation of :class:`WaitingForMeActiveRepository`.

    Uses ``INSERT ... ON CONFLICT DO UPDATE`` to upsert the active row.
    On conflict, ``waiting_since`` and ``notified_at`` are preserved
    (not overwritten by the UPDATE).
    """

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        session: AsyncSession | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._shared_session = session

    def _session(self) -> _SessionContext:
        if self._shared_session is not None:
            return _SessionContext(self._shared_session, owns=False)
        return _SessionContext(self._session_factory(), owns=True)

    async def upsert(
        self,
        *,
        user_id: str,
        chat_id: str,
        target_version: int,
        result_id: str,
        waiting_since: datetime,
        notified_at: datetime | None = None,
    ) -> str:
        async with self._session() as session:
            stmt = (
                pg_insert(WaitingForMeActiveRow)
                .values(
                    user_id=user_id,
                    chat_id=chat_id,
                    target_version=target_version,
                    result_id=result_id,
                    waiting_since=waiting_since,
                    notified_at=notified_at,
                )
                .on_conflict_do_update(
                    index_elements=["user_id", "chat_id"],
                    set_={
                        "target_version": target_version,
                        "result_id": result_id,
                        "acknowledged_at": None,
                        "updated_at": datetime.now(timezone.utc),
                    },
                )
                .returning(WaitingForMeActiveRow.id)
            )
            result = await session.execute(stmt)
            return str(result.scalar_one())

    async def delete(self, *, user_id: str, chat_id: str) -> bool:
        from sqlalchemy import delete as sa_delete

        async with self._session() as session:
            stmt = sa_delete(WaitingForMeActiveRow).where(
                WaitingForMeActiveRow.user_id == user_id,
                WaitingForMeActiveRow.chat_id == chat_id,
            )
            result = cast(CursorResult[Any], await session.execute(stmt))
            return result.rowcount > 0

    async def delete_if_version(
        self,
        *,
        active_id: str,
        user_id: str,
        target_version: int,
    ) -> WaitingForMeActive | None:
        """Atomically delete if id + user_id + target_version match."""
        from sqlalchemy import delete as sa_delete

        async with self._session() as session:
            stmt = (
                sa_delete(WaitingForMeActiveRow)
                .where(
                    WaitingForMeActiveRow.id == active_id,
                    WaitingForMeActiveRow.user_id == user_id,
                    WaitingForMeActiveRow.target_version == target_version,
                )
                .returning(WaitingForMeActiveRow)
            )
            result = await session.execute(stmt)
            row = result.scalar_one_or_none()
            if row is None:
                return None
            return self._row_to_domain(row)

    async def get(
        self,
        *,
        user_id: str,
        chat_id: str,
    ) -> WaitingForMeActive | None:
        async with self._session() as session:
            stmt = select(WaitingForMeActiveRow).where(
                WaitingForMeActiveRow.user_id == user_id,
                WaitingForMeActiveRow.chat_id == chat_id,
            )
            row = (await session.execute(stmt)).scalar_one_or_none()
            if row is None:
                return None
            return self._row_to_domain(row)

    async def get_by_id(self, active_id: str) -> WaitingForMeActive | None:
        async with self._session() as session:
            stmt = select(WaitingForMeActiveRow).where(
                WaitingForMeActiveRow.id == active_id,
            )
            row = (await session.execute(stmt)).scalar_one_or_none()
            if row is None:
                return None
            return self._row_to_domain(row)

    async def list_active(
        self,
        *,
        user_id: str,
        current_versions: dict[str, int],
    ) -> list[WaitingForMeActive]:
        async with self._session() as session:
            stmt = select(WaitingForMeActiveRow).where(
                WaitingForMeActiveRow.user_id == user_id,
            )
            rows = (await session.execute(stmt)).scalars().all()
            return [
                self._row_to_domain(r)
                for r in rows
                if current_versions.get(r.chat_id) == r.target_version
            ]

    async def list_all_for_user(self, *, user_id: str) -> list[WaitingForMeActive]:
        async with self._session() as session:
            stmt = select(WaitingForMeActiveRow).where(
                WaitingForMeActiveRow.user_id == user_id,
            )
            rows = (await session.execute(stmt)).scalars().all()
            return [self._row_to_domain(r) for r in rows]

    async def acknowledge(
        self,
        *,
        user_id: str,
        chat_id: str,
        acknowledged_at: datetime,
    ) -> bool:
        from sqlalchemy import update as sa_update

        async with self._session() as session:
            stmt = (
                sa_update(WaitingForMeActiveRow)
                .where(
                    WaitingForMeActiveRow.user_id == user_id,
                    WaitingForMeActiveRow.chat_id == chat_id,
                )
                .values(
                    acknowledged_at=acknowledged_at,
                    updated_at=datetime.now(timezone.utc),
                )
            )
            result = cast(CursorResult[Any], await session.execute(stmt))
            return result.rowcount > 0

    async def snooze(
        self,
        *,
        user_id: str,
        chat_id: str,
        snoozed_until: datetime,
    ) -> bool:
        from sqlalchemy import update as sa_update

        async with self._session() as session:
            stmt = (
                sa_update(WaitingForMeActiveRow)
                .where(
                    WaitingForMeActiveRow.user_id == user_id,
                    WaitingForMeActiveRow.chat_id == chat_id,
                )
                .values(
                    snoozed_until=snoozed_until,
                    updated_at=datetime.now(timezone.utc),
                )
            )
            result = cast(CursorResult[Any], await session.execute(stmt))
            return result.rowcount > 0

    async def list_expired_snoozes(
        self,
        *,
        now: datetime,
        limit: int = 50,
    ) -> list[WaitingForMeActive]:
        from sqlalchemy import select

        async with self._session() as session:
            stmt = (
                select(WaitingForMeActiveRow)
                .where(
                    WaitingForMeActiveRow.snoozed_until.isnot(None),
                    WaitingForMeActiveRow.snoozed_until <= now,
                )
                .limit(limit)
            )
            rows = (await session.execute(stmt)).scalars().all()
            return [self._row_to_domain(r) for r in rows]

    async def clear_snooze(
        self,
        *,
        user_id: str,
        chat_id: str,
    ) -> bool:
        from sqlalchemy import update as sa_update

        async with self._session() as session:
            stmt = (
                sa_update(WaitingForMeActiveRow)
                .where(
                    WaitingForMeActiveRow.user_id == user_id,
                    WaitingForMeActiveRow.chat_id == chat_id,
                )
                .values(
                    snoozed_until=None,
                    updated_at=datetime.now(timezone.utc),
                )
            )
            result = cast(CursorResult[Any], await session.execute(stmt))
            return result.rowcount > 0

    async def apply_if_version(
        self,
        *,
        active_id: str,
        user_id: str,
        target_version: int,
        mutate: dict[str, datetime],
    ) -> bool:
        """Atomically apply a mutation if version matches."""
        from sqlalchemy import update as sa_update

        async with self._session() as session:
            stmt = (
                sa_update(WaitingForMeActiveRow)
                .where(
                    WaitingForMeActiveRow.id == active_id,
                    WaitingForMeActiveRow.user_id == user_id,
                    WaitingForMeActiveRow.target_version == target_version,
                )
                .values(
                    **mutate,
                    updated_at=datetime.now(timezone.utc),
                )
            )
            result = cast(CursorResult[Any], await session.execute(stmt))
            return result.rowcount > 0

    @staticmethod
    def _row_to_domain(row: WaitingForMeActiveRow) -> WaitingForMeActive:
        return WaitingForMeActive(
            id=str(row.id),
            user_id=str(row.user_id),
            chat_id=row.chat_id,
            target_version=row.target_version,
            result_id=str(row.result_id),
            waiting_since=row.waiting_since,
            notified_at=row.notified_at,
            acknowledged_at=row.acknowledged_at,
            snoozed_until=row.snoozed_until,
        )


# --- PostgresAnalysisCommitRepository ----------------------------------------


class PostgresAnalysisCommitRepository:
    """PostgreSQL implementation of :class:`AnalysisCommitRepository`.

    All four steps (lock, version check, insert result, manage active,
    mark processed) run in one transaction with ``SELECT ... FOR UPDATE``
    on the chat row. If the version changed during processing, the
    transaction rolls back without writing anything.
    """

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        self._session_factory = session_factory

    async def commit_if_current(
        self,
        *,
        user_id: str,
        chat_id: str,
        target_version: int,
        analysis: PreparedAnalysis,
    ) -> AnalysisCommitOutcome:
        from dataclasses import replace

        from sqlalchemy import delete as sa_delete
        from sqlalchemy import update as sa_update

        async with self._session_factory() as session:
            try:
                # 1. Lock the chat row.
                lock_stmt = (
                    select(ChatRow)
                    .where(
                        ChatRow.user_id == user_id,
                        ChatRow.chat_id == chat_id,
                    )
                    .with_for_update()
                )
                chat_row = (await session.execute(lock_stmt)).scalar_one_or_none()

                if chat_row is None:
                    await session.rollback()
                    return AnalysisCommitOutcome(status="missing", result_id=None)

                # 2. Version check.
                if chat_row.activity_version != target_version:
                    await session.rollback()
                    return AnalysisCommitOutcome(status="stale", result_id=None)

                # 3. Insert result (merge conversation_snapshot).
                result_to_save = replace(
                    analysis.result,
                    conversation_snapshot=analysis.conversation_snapshot,
                )
                result_stmt = (
                    pg_insert(WaitingForMeResultRow)
                    .values(
                        user_id=user_id,
                        chat_id=chat_id,
                        target_version=target_version,
                        decision=result_to_save.decision.value,
                        next_owner=result_to_save.next_owner.value
                        if result_to_save.next_owner
                        else None,
                        open_obligation=result_to_save.open_obligation,
                        confidence=result_to_save.confidence,
                        reason=result_to_save.reason,
                        summary=result_to_save.summary,
                        conversation_snapshot=result_to_save.conversation_snapshot,
                        model=result_to_save.model,
                        prompt_version=result_to_save.prompt_version,
                        analyzer_version=result_to_save.analyzer_version,
                    )
                    .returning(WaitingForMeResultRow.id)
                )
                result_id = str((await session.execute(result_stmt)).scalar_one())

                # 4. Manage active state.
                now = datetime.now(timezone.utc)
                if result_to_save.decision == WaitingForMeDecision.WAITING_FOR_ME:
                    # Read existing for waiting_since preservation.
                    active_stmt = select(WaitingForMeActiveRow).where(
                        WaitingForMeActiveRow.user_id == user_id,
                        WaitingForMeActiveRow.chat_id == chat_id,
                    )
                    existing = (await session.execute(active_stmt)).scalar_one_or_none()

                    upsert_stmt = (
                        pg_insert(WaitingForMeActiveRow)
                        .values(
                            user_id=user_id,
                            chat_id=chat_id,
                            target_version=target_version,
                            result_id=result_id,
                            waiting_since=(existing.waiting_since if existing else now),
                            notified_at=(existing.notified_at if existing else None),
                        )
                        .on_conflict_do_update(
                            index_elements=["user_id", "chat_id"],
                            set_={
                                "target_version": target_version,
                                "result_id": result_id,
                                "acknowledged_at": None,
                                "updated_at": now,
                            },
                        )
                    )
                    await session.execute(upsert_stmt)
                else:
                    delete_stmt = sa_delete(WaitingForMeActiveRow).where(
                        WaitingForMeActiveRow.user_id == user_id,
                        WaitingForMeActiveRow.chat_id == chat_id,
                    )
                    await session.execute(delete_stmt)

                # 5. Mark processed.
                mark_stmt = (
                    sa_update(ChatRow)
                    .where(
                        ChatRow.user_id == user_id,
                        ChatRow.chat_id == chat_id,
                        ChatRow.activity_version == target_version,
                    )
                    .values(
                        last_processed_version=target_version,
                        next_analysis_at=None,
                        updated_at=now,
                    )
                )
                await session.execute(mark_stmt)

                await session.commit()
                return AnalysisCommitOutcome(
                    status="committed",
                    result_id=result_id,
                )
            except Exception:
                await session.rollback()
                raise
