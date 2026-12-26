"""Persistence for versioned message enrichment state."""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timedelta
from typing import Any, Protocol, cast, runtime_checkable

from sqlalchemy import (
    ColumnElement,
    CursorResult,
    and_,
    case,
    false,
    null,
    or_,
    select,
    update,
)
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from echo_v2.domain.media_enrichment import (
    EnrichmentKind,
    EnrichmentStatus,
    MessageEnrichment,
)
from echo_v2.persistence.orm import MessageEnrichmentRow


@runtime_checkable
class MessageEnrichmentRepository(Protocol):  # pragma: no cover - interface only
    async def get(
        self, *, message_id: str, enrichment_version: str
    ) -> MessageEnrichment | None: ...

    async def claim(
        self,
        *,
        message_id: str,
        enrichment_version: str,
        owner: str,
        lease_seconds: int,
        now: datetime,
        current_edited_at: datetime | None = None,
    ) -> MessageEnrichment | None: ...

    async def complete(
        self,
        *,
        message_id: str,
        enrichment_version: str,
        owner: str,
        kind: EnrichmentKind,
        text: str,
        model: str | None,
        now: datetime,
        source_edited_at: datetime | None = None,
    ) -> bool: ...

    async def fail(
        self,
        *,
        message_id: str,
        enrichment_version: str,
        owner: str,
        error: str,
        next_retry_at: datetime | None,
        terminal: bool,
        now: datetime,
        text: str | None = None,
    ) -> bool: ...

    async def defer(
        self,
        *,
        message_id: str,
        enrichment_version: str,
        owner: str,
        next_retry_at: datetime,
        now: datetime,
        text: str | None = None,
    ) -> bool:
        """Budget deferral — restores PENDING without consuming a failed
        attempt (rolls the claim's increment back). The partial payload
        is preserved as the row's text (the per-message source of
        truth for partial evidence)."""
        ...


class InMemoryMessageEnrichmentRepository:
    def __init__(self) -> None:
        self.records: dict[tuple[str, str], MessageEnrichment] = {}
        self._lock = asyncio.Lock()

    async def get(
        self, *, message_id: str, enrichment_version: str
    ) -> MessageEnrichment | None:
        async with self._lock:
            return self.records.get((message_id, enrichment_version))

    async def claim(
        self,
        *,
        message_id: str,
        enrichment_version: str,
        owner: str,
        lease_seconds: int,
        now: datetime,
        current_edited_at: datetime | None = None,
    ) -> MessageEnrichment | None:
        async with self._lock:
            key = (message_id, enrichment_version)
            current = self.records.get(key)
            # Revision fence (DIRECTIONAL — only a strictly NEWER
            # revision supersedes): a row produced from an older
            # revision of the message is not state at all — it is
            # re-claimable fresh (attempts reset, previous content
            # artifacts cleared), whatever its status, backoff or
            # lease. The reverse ordering never supersedes: a worker
            # holding a STALE message snapshot (an older revision, or a
            # never-edited one against an edited row) cannot clobber a
            # newer revision's claim, retry counter or enrichment —
            # its claim falls through to the normal lease/ladder checks
            # and is refused while the newer lease is active.
            stale = current is not None and (
                (current.source_edited_at is None and current_edited_at is not None)
                or (
                    current.source_edited_at is not None
                    and current_edited_at is not None
                    and current_edited_at > current.source_edited_at
                )
            )
            if stale:
                current = None
            elif current is not None and current.source_edited_at != current_edited_at:
                # The row belongs to a NEWER revision (not stale — the
                # claimer's revision is not strictly newer, and not the
                # same): an older revision NEVER reclaims, regardless
                # of the row's status (failed, pending, expired lease,
                # completed, terminal) — the claim is refused and the
                # newer revision's state survives untouched.
                return None
            if current is not None:
                if (
                    current.status is EnrichmentStatus.COMPLETED
                    or current.status is EnrichmentStatus.TERMINAL
                ):
                    return None
                if current.next_retry_at is not None and current.next_retry_at > now:
                    return None
                if (
                    current.status is EnrichmentStatus.PROCESSING
                    and current.lease_expires_at is not None
                    and current.lease_expires_at > now
                ):
                    return None
            attempts = (current.attempts if current else 0) + 1
            claimed = MessageEnrichment(
                message_id=message_id,
                enrichment_version=enrichment_version,
                status=EnrichmentStatus.PROCESSING,
                kind=current.kind if current else None,
                text=current.text if current else None,
                model=current.model if current else None,
                error=None,
                attempts=attempts,
                lease_owner=owner,
                lease_expires_at=now + timedelta(seconds=lease_seconds),
                next_retry_at=None,
                enriched_at=current.enriched_at if current else None,
                updated_at=now,
                # The claim records the revision it is producing for:
                # a failure/deferral keeps the ladder bound to THIS
                # revision (bounded retries — a later claim for the same
                # revision advances the same attempt counter), and a
                # concurrent claim for the SAME revision sees a matching
                # row (never stale) so the active lease is respected.
                source_edited_at=current_edited_at,
            )
            self.records[key] = claimed
            return claimed

    async def complete(
        self,
        *,
        message_id: str,
        enrichment_version: str,
        owner: str,
        kind: EnrichmentKind,
        text: str,
        model: str | None,
        now: datetime,
        source_edited_at: datetime | None = None,
    ) -> bool:
        async with self._lock:
            key = (message_id, enrichment_version)
            current = self.records.get(key)
            if (
                current is None
                or current.lease_owner != owner
                or current.status is not EnrichmentStatus.PROCESSING
            ):
                return False
            self.records[key] = MessageEnrichment(
                message_id=message_id,
                enrichment_version=enrichment_version,
                status=EnrichmentStatus.COMPLETED,
                kind=kind,
                text=text,
                model=model,
                attempts=current.attempts,
                enriched_at=now,
                updated_at=now,
                source_edited_at=source_edited_at,
            )
            return True

    async def fail(
        self,
        *,
        message_id: str,
        enrichment_version: str,
        owner: str,
        error: str,
        next_retry_at: datetime | None,
        terminal: bool,
        now: datetime,
        text: str | None = None,
    ) -> bool:
        async with self._lock:
            key = (message_id, enrichment_version)
            current = self.records.get(key)
            if current is None or current.lease_owner != owner:
                return False
            self.records[key] = MessageEnrichment(
                message_id=message_id,
                enrichment_version=enrichment_version,
                status=EnrichmentStatus.TERMINAL
                if terminal
                else EnrichmentStatus.FAILED,
                kind=current.kind,
                text=text,
                model=current.model,
                error=error,
                attempts=current.attempts,
                next_retry_at=next_retry_at,
                updated_at=now,
                source_edited_at=current.source_edited_at,
            )
            return True

    async def defer(
        self,
        *,
        message_id: str,
        enrichment_version: str,
        owner: str,
        next_retry_at: datetime,
        now: datetime,
        text: str | None = None,
    ) -> bool:
        """Budget deferral — NOT a failed attempt.

        Restores the row to PENDING with a retry time and rolls the
        claim's attempt increment back, so window-budget deferrals
        never consume the bounded failure ladder (the deferred work is
        automatically eligible again at ``next_retry_at``, across day
        boundaries). The partial payload is preserved as the row's
        text (never discarded). Only the current lease owner may defer.
        """
        async with self._lock:
            key = (message_id, enrichment_version)
            current = self.records.get(key)
            if current is None or current.lease_owner != owner:
                return False
            self.records[key] = MessageEnrichment(
                message_id=message_id,
                enrichment_version=enrichment_version,
                status=EnrichmentStatus.PENDING,
                kind=current.kind,
                text=text,
                model=current.model,
                error="budget_deferred",
                attempts=max(0, current.attempts - 1),
                lease_owner=None,
                lease_expires_at=None,
                next_retry_at=next_retry_at,
                updated_at=now,
                source_edited_at=current.source_edited_at,
            )
            return True


class PostgresMessageEnrichmentRepository:  # pragma: no cover - exercised by Postgres integration tests
    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    async def get(
        self, *, message_id: str, enrichment_version: str
    ) -> MessageEnrichment | None:
        async with self._session_factory() as session:
            row = (
                await session.execute(
                    select(MessageEnrichmentRow).where(
                        MessageEnrichmentRow.message_id == message_id,
                        MessageEnrichmentRow.enrichment_version == enrichment_version,
                    )
                )
            ).scalar_one_or_none()
            return _to_domain(row) if row else None

    async def claim(
        self,
        *,
        message_id: str,
        enrichment_version: str,
        owner: str,
        lease_seconds: int,
        now: datetime,
        current_edited_at: datetime | None = None,
    ) -> MessageEnrichment | None:
        expires = now + timedelta(seconds=lease_seconds)
        # Revision fence (DIRECTIONAL — only a strictly NEWER revision
        # supersedes): a row whose recorded source revision is OLDER
        # than the claimer's was produced from different content — it
        # is re-claimable fresh (attempts reset, previous text/kind
        # cleared), whatever its status, backoff or lease. The reverse
        # ordering never supersedes: a worker holding a stale message
        # snapshot (an older revision, or a never-edited one against an
        # edited row) cannot clobber a newer revision's claim — NULL is
        # the oldest revision (never-edited), so a NULL claimer never
        # supersedes a non-NULL row, and a non-NULL claimer supersedes
        # only rows recorded strictly before it.
        stale: ColumnElement[bool]
        if current_edited_at is None:
            stale = false()
        else:
            stale = or_(
                MessageEnrichmentRow.source_edited_at.is_(None),
                MessageEnrichmentRow.source_edited_at < current_edited_at,
            )
        async with self._session_factory() as session:
            insert = (
                pg_insert(MessageEnrichmentRow)
                .values(
                    id=str(uuid.uuid4()),
                    message_id=message_id,
                    enrichment_version=enrichment_version,
                    status=EnrichmentStatus.PROCESSING.value,
                    lease_owner=owner,
                    lease_expires_at=expires,
                    attempts=1,
                    updated_at=now,
                    source_edited_at=current_edited_at,
                )
                .on_conflict_do_nothing(
                    index_elements=["message_id", "enrichment_version"]
                )
            )
            await session.execute(insert)
            # The normal retry/lease branch requires REVISION EQUALITY:
            # only the same revision advances the ladder (bounded
            # retries, backoff, lease rules), and only a STRICTLY NEWER
            # revision supersedes. An OLDER revision matches neither
            # branch — rejected regardless of the row's status (failed,
            # pending, expired lease, completed, terminal).
            revision_match = MessageEnrichmentRow.source_edited_at.is_not_distinct_from(
                current_edited_at
            )
            claimable = or_(
                MessageEnrichmentRow.status.in_(
                    [
                        EnrichmentStatus.PENDING.value,
                        EnrichmentStatus.FAILED.value,
                    ]
                ),
                and_(
                    MessageEnrichmentRow.status == EnrichmentStatus.PROCESSING.value,
                    MessageEnrichmentRow.lease_expires_at <= now,
                ),
            )
            retry_gate = or_(
                MessageEnrichmentRow.next_retry_at.is_(None),
                MessageEnrichmentRow.next_retry_at <= now,
            )
            stmt = (
                update(MessageEnrichmentRow)
                .where(
                    MessageEnrichmentRow.message_id == message_id,
                    MessageEnrichmentRow.enrichment_version == enrichment_version,
                    or_(and_(revision_match, claimable, retry_gate), stale),
                )
                .values(
                    status=EnrichmentStatus.PROCESSING.value,
                    lease_owner=owner,
                    lease_expires_at=expires,
                    attempts=case((stale, 1), else_=MessageEnrichmentRow.attempts + 1),
                    error=None,
                    next_retry_at=None,
                    text=case((stale, null()), else_=MessageEnrichmentRow.text),
                    kind=case((stale, null()), else_=MessageEnrichmentRow.kind),
                    updated_at=now,
                    # The claim records the revision it is producing
                    # for: failures keep the retry ladder bound to THIS
                    # revision (bounded retries — a later claim for the
                    # same revision advances the same counter), and a
                    # concurrent claim for the SAME revision sees a
                    # matching row (never stale) so the active lease is
                    # respected. A claim for a DIFFERENT (newer)
                    # revision legitimately supersedes the old
                    # production.
                    source_edited_at=current_edited_at,
                )
            )
            await session.execute(stmt)
            await session.commit()
        return await self.get(
            message_id=message_id, enrichment_version=enrichment_version
        )

    async def complete(
        self,
        *,
        message_id: str,
        enrichment_version: str,
        owner: str,
        kind: EnrichmentKind,
        text: str,
        model: str | None,
        now: datetime,
        source_edited_at: datetime | None = None,
    ) -> bool:
        async with self._session_factory() as session:
            result = cast(
                CursorResult[Any],
                await session.execute(
                    update(MessageEnrichmentRow)
                    .where(
                        MessageEnrichmentRow.message_id == message_id,
                        MessageEnrichmentRow.enrichment_version == enrichment_version,
                        MessageEnrichmentRow.status
                        == EnrichmentStatus.PROCESSING.value,
                        MessageEnrichmentRow.lease_owner == owner,
                    )
                    .values(
                        status=EnrichmentStatus.COMPLETED.value,
                        kind=kind.value,
                        text=text,
                        model=model,
                        enriched_at=now,
                        lease_owner=None,
                        lease_expires_at=None,
                        updated_at=now,
                        source_edited_at=source_edited_at,
                    )
                ),
            )
            await session.commit()
            return result.rowcount == 1

    async def fail(
        self,
        *,
        message_id: str,
        enrichment_version: str,
        owner: str,
        error: str,
        next_retry_at: datetime | None,
        terminal: bool,
        now: datetime,
        text: str | None = None,
    ) -> bool:
        async with self._session_factory() as session:
            result = cast(
                CursorResult[Any],
                await session.execute(
                    update(MessageEnrichmentRow)
                    .where(
                        MessageEnrichmentRow.message_id == message_id,
                        MessageEnrichmentRow.enrichment_version == enrichment_version,
                        MessageEnrichmentRow.status
                        == EnrichmentStatus.PROCESSING.value,
                        MessageEnrichmentRow.lease_owner == owner,
                    )
                    .values(
                        status=(
                            EnrichmentStatus.TERMINAL
                            if terminal
                            else EnrichmentStatus.FAILED
                        ).value,
                        error=error,
                        text=text,
                        next_retry_at=next_retry_at,
                        lease_owner=None,
                        lease_expires_at=None,
                        updated_at=now,
                    )
                ),
            )
            await session.commit()
            return result.rowcount == 1

    async def defer(
        self,
        *,
        message_id: str,
        enrichment_version: str,
        owner: str,
        next_retry_at: datetime,
        now: datetime,
        text: str | None = None,
    ) -> bool:
        """Budget deferral — NOT a failed attempt (see the in-memory
        repository's ``defer`` for the semantics)."""
        async with self._session_factory() as session:
            result = cast(
                CursorResult[Any],
                await session.execute(
                    update(MessageEnrichmentRow)
                    .where(
                        MessageEnrichmentRow.message_id == message_id,
                        MessageEnrichmentRow.enrichment_version == enrichment_version,
                        MessageEnrichmentRow.status
                        == EnrichmentStatus.PROCESSING.value,
                        MessageEnrichmentRow.lease_owner == owner,
                    )
                    .values(
                        status=EnrichmentStatus.PENDING.value,
                        error="budget_deferred",
                        text=text,
                        attempts=MessageEnrichmentRow.attempts - 1,
                        lease_owner=None,
                        lease_expires_at=None,
                        next_retry_at=next_retry_at,
                        updated_at=now,
                    )
                ),
            )
            await session.commit()
            return result.rowcount == 1


def _to_domain(
    row: MessageEnrichmentRow,
) -> MessageEnrichment:  # pragma: no cover - Postgres adapter path
    return MessageEnrichment(
        message_id=str(row.message_id),
        enrichment_version=row.enrichment_version,
        status=EnrichmentStatus(row.status),
        kind=EnrichmentKind(row.kind) if row.kind else None,
        text=row.text,
        model=row.model,
        error=row.error,
        attempts=row.attempts,
        lease_owner=row.lease_owner,
        lease_expires_at=row.lease_expires_at,
        next_retry_at=row.next_retry_at,
        enriched_at=row.enriched_at,
        updated_at=row.updated_at,
        source_edited_at=row.source_edited_at,
    )


__all__ = [
    "InMemoryMessageEnrichmentRepository",
    "MessageEnrichmentRepository",
    "PostgresMessageEnrichmentRepository",
]
