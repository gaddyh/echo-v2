"""WahaChatMetadataSyncService — one sweep loop for chat display names.

Group (``@g.us``) and newsletter (``@newsletter``) names are mutable
metadata resolved through the existing agent command queue: this loop
decides **when** a session needs a ``get_chat_metadata`` command and
enqueues it; the agent fetches both lists from its local WAHA and the
result is applied by
:meth:`echo_v2.services.waha_session_service.WahaSessionService` (see
``_handle_chat_metadata``). The loop never touches WAHA itself, never
runs in the message-ingestion path, and performs at most one enqueue
per session per cooldown window — a metadata API request is never made
per incoming message.

Triggers (one shared mechanism):

1. **Periodic refresh / connected / backfill** — connected sessions
   whose ``waha_sessions.chat_metadata_synced_at`` is NULL (never
   synced: covers freshly connected sessions and the initial backfill
   of existing chats) or older than the refresh interval (default
   24 h — group and newsletter renames surface within that window).
2. **Unknown chat** — users that have at least one group/newsletter
   chat row with an empty ``chat_name``; the first message creates the
   row unnamed and the next sweep enqueues a resolution. A chat that is
   genuinely nameless on WhatsApp stays unnamed (data, not a bug) — the
   per-session cooldown bounds the re-sync attempts so it cannot cause
   a request storm.

The command queue's own guards do the rest: an active command for the
same ``(session, action)`` is never duplicated, claims are
lease-bounded, attempts are capped, and the sync stamp is only written
after a complete successful payload — so failures and partial syncs are
retried at the cooldown cadence, never hot-looped.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from typing import Protocol, runtime_checkable

from echo_v2.domain.waha import WahaCommandAction, WahaSessionAssignment
from echo_v2.persistence.waha_sessions import WahaSessionRepository

__all__ = ["WahaChatMetadataSyncService"]

_logger = logging.getLogger("echo_v2.services.waha_chat_metadata_sync")

_CONNECTED = "connected"


@runtime_checkable
class UnnamedGroupChatSource(Protocol):
    """Read side for the name-missing trigger."""

    async def list_users_with_unnamed_group_chats(self) -> list[str]: ...


class WahaChatMetadataSyncService:
    """Enqueue ``get_chat_metadata`` for sessions due a name refresh."""

    def __init__(
        self,
        *,
        sessions: WahaSessionRepository,
        chat_state_repo: UnnamedGroupChatSource | None = None,
        guard_chat_state_repo: UnnamedGroupChatSource | None = None,
        poll_interval_seconds: float = 300.0,
        refresh_seconds: float = 86400.0,
        cooldown_seconds: float = 3600.0,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._sessions = sessions
        self._chat_state = chat_state_repo
        self._guard_chat_state = guard_chat_state_repo
        self._poll_interval_seconds = poll_interval_seconds
        self._refresh_seconds = refresh_seconds
        self._cooldown_seconds = cooldown_seconds
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        # In-memory per-session throttle for sweep-triggered enqueues.
        # Cleared on restart (one extra sync per session) — the durable
        # guards (active-command dedup, attempt caps, sync stamp) bound
        # everything else.
        self._last_trigger: dict[str, datetime] = {}

    async def run_sweep(self) -> int:
        """One sweep; returns the number of newly enqueued commands."""
        now = self._clock()
        enqueued = 0

        candidates = await self._sessions.list_metadata_sync_candidates(
            now - timedelta(seconds=self._refresh_seconds)
        )
        for assignment in candidates:
            if await self._enqueue_sync(assignment, now):
                enqueued += 1

        user_ids: set[str] = set()
        if self._guard_chat_state is not None:
            user_ids.update(
                await self._guard_chat_state.list_users_with_unnamed_group_chats()
            )
        if self._chat_state is not None:
            user_ids.update(
                await self._chat_state.list_users_with_unnamed_group_chats()
            )
        for user_id in sorted(user_ids):
            user_assignment = await self._sessions.get_by_user(user_id)
            if user_assignment is None:
                # Not a WAHA-monitored user (Green/Baileys) — their names
                # come from their own providers.
                continue
            if await self._enqueue_sync(user_assignment, now):
                enqueued += 1

        if enqueued:
            _logger.info(
                "waha chat metadata sweep enqueued=%d unnamed_users=%d",
                enqueued,
                len(user_ids),
            )
        return enqueued

    async def _enqueue_sync(
        self, assignment: WahaSessionAssignment, now: datetime
    ) -> bool:
        if assignment.status != _CONNECTED:
            return False
        last = self._last_trigger.get(assignment.session_name)
        if last is not None and (now - last).total_seconds() < self._cooldown_seconds:
            return False
        self._last_trigger[assignment.session_name] = now
        enqueued = await self._sessions.enqueue(
            assignment.session_name,
            worker_id=assignment.worker_id,
            action=WahaCommandAction.GET_CHAT_METADATA,
        )
        if enqueued:
            _logger.info(
                "waha chat metadata sync enqueued session=%s worker=%s",
                assignment.session_name,
                assignment.worker_id,
            )
        return enqueued

    async def run_loop(self) -> None:
        while True:
            try:
                await self.run_sweep()
            except asyncio.CancelledError:
                raise
            except Exception:
                _logger.exception("WAHA chat metadata sweep failed")
            await asyncio.sleep(self._poll_interval_seconds)
