"""Per-chat Guard analysis locks.

Serializes whole Guard analysis batches per (child, chat) across workers
and application instances. The lock must span LLM round-trips, so it is a
PostgreSQL **session-scoped** advisory lock (``pg_try_advisory_lock``) held
on a dedicated connection — not the transaction-scoped
``pg_advisory_xact_lock`` used elsewhere in the codebase, which would pin
an open transaction across the analysis.

Release safety: the context manager unlocks and closes in ``finally``, so
success, failure, cancellation and externally-imposed timeouts (which
cancel the task) all release the lock. If unlocking fails or is
interrupted, the physical connection may still hold the session-scoped
lock — it is invalidated (discarded from the pool) so it can never be
reused while potentially holding the lock; Postgres releases the lock
when the discarded connection closes. If the connection dies outright,
Postgres releases the lock automatically.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Protocol

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

_logger = logging.getLogger("echo_v2.persistence.guard_chat_lock")

__all__ = [
    "GuardChatLock",
    "InMemoryGuardChatLock",
    "PostgresGuardChatLock",
]


class GuardChatLock(Protocol):
    @asynccontextmanager
    def try_acquire(self, *, child_user_id: str, chat_id: str) -> AsyncIterator[bool]:
        """Yield ``True`` when the caller owns the per-chat analysis lock."""
        ...


def _lock_key(child_user_id: str, chat_id: str) -> int:
    """Stable 64-bit advisory lock key from the (child, chat) identity."""
    return int(
        hashlib.sha256(
            f"guard-analysis:{child_user_id}:{chat_id}".encode()
        ).hexdigest()[:15],
        16,
    )


class PostgresGuardChatLock:
    """Cross-worker, cross-instance per-chat lock via session-scoped advisory locks."""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    @asynccontextmanager
    async def try_acquire(
        self, *, child_user_id: str, chat_id: str
    ) -> AsyncIterator[bool]:
        key = _lock_key(child_user_id, chat_id)
        session = self._session_factory()
        acquired = False
        try:
            try:
                result = await session.execute(
                    text("SELECT pg_try_advisory_lock(:key)"), {"key": key}
                )
            except BaseException:
                # The acquisition outcome is unknown — the server may have
                # granted the session-scoped lock before the cancellation or
                # error arrived. A connection that may still hold the lock
                # must never return to the pool.
                await self._discard(session, child_user_id, chat_id)
                raise
            acquired = bool(result.scalar_one())
            yield acquired
        finally:
            if acquired:
                try:
                    result = await session.execute(
                        text("SELECT pg_advisory_unlock(:key)"), {"key": key}
                    )
                    if not result.scalar_one():
                        _logger.warning(
                            "pg_advisory_unlock reported the Guard chat lock "
                            "was not held child_user_id=%s chat_id=%s",
                            child_user_id,
                            chat_id,
                        )
                except asyncio.CancelledError:
                    # Unlock interrupted: the connection may still hold the
                    # lock — discard it, then let the cancellation proceed.
                    await self._discard(session, child_user_id, chat_id)
                    raise
                except Exception:
                    _logger.exception(
                        "failed to release Guard chat lock child_user_id=%s "
                        "chat_id=%s; discarding the connection",
                        child_user_id,
                        chat_id,
                    )
                    await self._discard(session, child_user_id, chat_id)
            await session.close()

    async def _discard(
        self, session: AsyncSession, child_user_id: str, chat_id: str
    ) -> None:
        """Invalidate the connection so it never returns to the pool.

        The pooled connection may still hold the session-scoped advisory
        lock; invalidation closes it (Postgres releases the lock) instead of
        recycling it for reuse.
        """
        try:
            await session.invalidate()
        except BaseException:  # noqa: BLE001 — best-effort discard, keep logging
            _logger.critical(
                "could not invalidate the Guard chat lock connection "
                "child_user_id=%s chat_id=%s; the connection may be leaked "
                "rather than pooled",
                child_user_id,
                chat_id,
            )


class InMemoryGuardChatLock:
    """Process-local per-chat lock for unit tests and single-instance deployments."""

    def __init__(self) -> None:
        self._locked: set[tuple[str, str]] = set()

    @asynccontextmanager
    async def try_acquire(
        self, *, child_user_id: str, chat_id: str
    ) -> AsyncIterator[bool]:
        key = (child_user_id, chat_id)
        acquired = key not in self._locked
        if acquired:
            self._locked.add(key)
        try:
            yield acquired
        finally:
            if acquired:
                self._locked.discard(key)
