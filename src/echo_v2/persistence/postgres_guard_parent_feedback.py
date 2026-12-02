"""Postgres persistence for Guard parent usefulness feedback."""

from __future__ import annotations

from datetime import datetime, timezone
from types import TracebackType
from typing import cast

from sqlalchemy import CursorResult, delete, select, tuple_
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
)

from echo_v2.domain.guard_parent_feedback import (
    GuardFeedbackRating,
    GuardParentFeedback,
    GuardParentFeedbackEvent,
)
from echo_v2.persistence.guard_parent_feedback_repositories import (
    ordering_key,
)
from echo_v2.persistence.orm import (
    GuardParentFeedbackEventRow,
    GuardParentFeedbackRow,
)

__all__ = ["PostgresGuardParentFeedbackRepository"]


class _SessionContext:
    """Async context manager for session lifecycle (standalone vs shared)."""

    def __init__(self, session: AsyncSession | None, *, owns: bool) -> None:
        if session is None:  # pragma: no cover
            raise RuntimeError("No session available")
        self._session = session
        self._owns = owns

    async def __aenter__(self) -> AsyncSession:
        return self._session

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        if not self._owns:
            return
        try:
            if exc_type is None:
                await self._session.commit()
            else:
                await self._session.rollback()
        finally:
            await self._session.close()


class PostgresGuardParentFeedbackRepository:
    """PostgreSQL implementation of the parent feedback repository.

    Supports standalone mode (own session per call) and UoW mode (shared
    session — the enclosing unit of work owns the transaction boundary).
    ``record_response`` locks the effective row with ``FOR UPDATE`` so the
    event insert, the latest-answer upsert, and the caller's thank-you
    ``create_once`` serialize per notification-recipient pair.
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

    async def record_response(
        self,
        *,
        notification_action_id: str,
        guardian_user_id: str,
        child_user_id: str,
        guard_type: str,
        assessment_id: str | None,
        rating: GuardFeedbackRating,
        inbound_message_id: str,
        provider_timestamp: datetime | None,
    ) -> GuardParentFeedback:
        """Record one inbound response and return the effective rating row.

        Concurrency + duplicate-delivery contract:

        * The event insert is idempotent on the unique inbound message ID
          (``ON CONFLICT DO NOTHING``); on a duplicate, the *stored* event
          row is the immutable identity — newly supplied (possibly
          conflicting) rating/timestamp fields are never applied.
        * ``SELECT ... FOR UPDATE`` cannot lock a nonexistent row, so two
          distinct first-time responses racing before the effective row
          exists would both attempt inserts (unique violation). The
          effective row is therefore initialized atomically with
          ``INSERT ... ON CONFLICT DO NOTHING`` from the stored event's
          identity fields, then locked and updated under the latest-answer
          ordering rule.
        * The row lock is held until the UoW commits, so the caller's
          thank-you ``create_once`` serializes per notification-recipient
          pair.
        """
        async with self._session() as session:
            # 1. Insert the event idempotently. A duplicate delivery
            #    inserts nothing; the stored event row (immutable
            #    identity) is loaded instead.
            event_row = (
                await session.execute(
                    pg_insert(GuardParentFeedbackEventRow)
                    .values(
                        notification_action_id=notification_action_id,
                        guardian_user_id=guardian_user_id,
                        child_user_id=child_user_id,
                        guard_type=guard_type,
                        rating=rating.value,
                        inbound_message_id=inbound_message_id,
                        provider_timestamp=provider_timestamp,
                    )
                    .on_conflict_do_nothing(index_elements=["inbound_message_id"])
                    .returning(GuardParentFeedbackEventRow)
                )
            ).scalar_one_or_none()
            if event_row is None:
                event_row = (
                    await session.execute(
                        select(GuardParentFeedbackEventRow).where(
                            GuardParentFeedbackEventRow.inbound_message_id
                            == inbound_message_id
                        )
                    )
                ).scalar_one()

            # 2. Atomically initialize the effective row from the stored
            #    event's identity. Concurrent first-time responses both
            #    succeed here; the ordering rule below reconciles them.
            await session.execute(
                pg_insert(GuardParentFeedbackRow)
                .values(
                    notification_action_id=notification_action_id,
                    guardian_user_id=guardian_user_id,
                    child_user_id=child_user_id,
                    guard_type=guard_type,
                    assessment_id=assessment_id,
                    rating=event_row.rating,
                    inbound_message_id=event_row.inbound_message_id,
                    provider_timestamp=event_row.provider_timestamp,
                    thank_you_scheduled=False,
                )
                .on_conflict_do_nothing(
                    index_elements=["notification_action_id", "guardian_user_id"]
                )
            )

            # 3. Lock the (now guaranteed to exist) effective row.
            row = (
                await session.execute(
                    select(GuardParentFeedbackRow)
                    .where(
                        GuardParentFeedbackRow.notification_action_id
                        == notification_action_id,
                        GuardParentFeedbackRow.guardian_user_id == guardian_user_id,
                    )
                    .with_for_update()
                )
            ).scalar_one()

            # 4. Latest-answer ordering: strictly greater wins. A duplicate
            #    delivery can never strictly exceed a row that already
            #    reflects its own stored event, so duplicates are no-ops.
            event_key = ordering_key(
                event_row.provider_timestamp, event_row.inbound_message_id
            )
            if event_key > ordering_key(row.provider_timestamp, row.inbound_message_id):
                # This response wins the latest-answer ordering.
                row.guard_type = guard_type
                row.assessment_id = assessment_id
                row.rating = event_row.rating
                row.inbound_message_id = event_row.inbound_message_id
                row.provider_timestamp = event_row.provider_timestamp
                row.updated_at = datetime.now(timezone.utc)
                await session.flush()
            return self._to_domain(row)

    async def mark_thank_you_scheduled(
        self,
        *,
        notification_action_id: str,
        guardian_user_id: str,
    ) -> None:
        async with self._session() as session:
            row = (
                await session.execute(
                    select(GuardParentFeedbackRow)
                    .where(
                        GuardParentFeedbackRow.notification_action_id
                        == notification_action_id,
                        GuardParentFeedbackRow.guardian_user_id == guardian_user_id,
                    )
                    .with_for_update()
                )
            ).scalar_one_or_none()
            if row is not None:
                row.thank_you_scheduled = True
                row.updated_at = datetime.now(timezone.utc)

    async def get(
        self,
        *,
        notification_action_id: str,
        guardian_user_id: str,
    ) -> GuardParentFeedback | None:
        async with self._session() as session:
            row = (
                await session.execute(
                    select(GuardParentFeedbackRow).where(
                        GuardParentFeedbackRow.notification_action_id
                        == notification_action_id,
                        GuardParentFeedbackRow.guardian_user_id == guardian_user_id,
                    )
                )
            ).scalar_one_or_none()
            return self._to_domain(row) if row is not None else None

    async def list_events(
        self, notification_action_id: str
    ) -> list[GuardParentFeedbackEvent]:
        async with self._session() as session:
            rows = (
                (
                    await session.execute(
                        select(GuardParentFeedbackEventRow)
                        .where(
                            GuardParentFeedbackEventRow.notification_action_id
                            == notification_action_id
                        )
                        .order_by(GuardParentFeedbackEventRow.persisted_at)
                    )
                )
                .scalars()
                .all()
            )
            return [self._to_event(row) for row in rows]

    async def delete_expired(self, *, cutoff: datetime, limit: int = 500) -> int:
        async with self._session() as session:
            event_ids = list(
                (
                    await session.execute(
                        select(GuardParentFeedbackEventRow.id)
                        .where(GuardParentFeedbackEventRow.persisted_at < cutoff)
                        .limit(limit)
                    )
                ).scalars()
            )
            deleted = 0
            if event_ids:
                result = cast(
                    CursorResult[object],
                    await session.execute(
                        delete(GuardParentFeedbackEventRow).where(
                            GuardParentFeedbackEventRow.id.in_(event_ids)
                        )
                    ),
                )
                deleted += result.rowcount
            remaining = max(limit - deleted, 0)
            if remaining > 0:
                expired_pairs = (
                    await session.execute(
                        select(
                            GuardParentFeedbackRow.notification_action_id,
                            GuardParentFeedbackRow.guardian_user_id,
                        )
                        .where(GuardParentFeedbackRow.updated_at < cutoff)
                        .limit(remaining)
                    )
                ).all()
                if expired_pairs:
                    result = cast(
                        CursorResult[object],
                        await session.execute(
                            delete(GuardParentFeedbackRow).where(
                                tuple_(
                                    GuardParentFeedbackRow.notification_action_id,
                                    GuardParentFeedbackRow.guardian_user_id,
                                ).in_(expired_pairs)
                            )
                        ),
                    )
                    deleted += result.rowcount
            return deleted

    @staticmethod
    def _to_domain(row: GuardParentFeedbackRow) -> GuardParentFeedback:
        return GuardParentFeedback(
            notification_action_id=str(row.notification_action_id),
            guardian_user_id=str(row.guardian_user_id),
            child_user_id=str(row.child_user_id),
            guard_type=row.guard_type,
            assessment_id=str(row.assessment_id) if row.assessment_id else None,
            rating=GuardFeedbackRating(row.rating),
            inbound_message_id=row.inbound_message_id,
            provider_timestamp=row.provider_timestamp,
            thank_you_scheduled=row.thank_you_scheduled,
            created_at=row.created_at,
            updated_at=row.updated_at,
        )

    @staticmethod
    def _to_event(row: GuardParentFeedbackEventRow) -> GuardParentFeedbackEvent:
        return GuardParentFeedbackEvent(
            id=str(row.id),
            notification_action_id=str(row.notification_action_id),
            guardian_user_id=str(row.guardian_user_id),
            child_user_id=str(row.child_user_id),
            guard_type=row.guard_type,
            rating=GuardFeedbackRating(row.rating),
            inbound_message_id=row.inbound_message_id,
            provider_timestamp=row.provider_timestamp,
            persisted_at=row.persisted_at,
        )
