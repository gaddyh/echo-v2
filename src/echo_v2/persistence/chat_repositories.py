"""Chat ingestion repository protocols and in-memory implementations.

Two repositories back the chat ingestion + analysis queue:

* :class:`MessageRepository` — stores immutable message records,
  deduplicated by ``(connection_id, provider_message_id)``.

* :class:`ChatStateRepository` — manages per-chat state that doubles
  as the analysis queue. ``upsert_on_message`` atomically increments
  ``activity_version`` and stores the ``next_analysis_at`` value
  computed by the service. ``list_due`` returns chats ready for
  processing. ``mark_processed`` is conditional on
  ``activity_version`` — it only succeeds if the version hasn't
  changed during processing.

The service owns the business logic (computing ``next_analysis_at``
from ``quiet_period`` + direction, filtering private/group chats).
The repos are thin persistence layers.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Protocol, runtime_checkable

from echo_v2.domain.chat import ChatState, Message
from echo_v2.domain.waiting_for_me import (
    AnalysisCommitOutcome,
    PreparedAnalysis,
    WaitingForMeActive,
    WaitingForMeDecision,
    WaitingForMeResult,
)
from echo_v2.ports.whatsapp import MessageDirection

# The stable-mode participant-label contract — mirrors the canonical
# pattern in services.guard_conversation.PARTICIPANT_ID_PATTERN; kept
# local to avoid a persistence→services import cycle.
PARTICIPANT_LABEL_PATTERN = re.compile(r"P[1-9][0-9]{0,3}")


class AnalysisTarget(str, Enum):
    """Which analysis queue owns a newly ingested message."""

    WFM = "wfm"
    GUARD = "guard"
    NONE = "none"


#: The outcome of applying a bot ``MESSAGE_EDIT`` to its target
#: message: ``applied`` (the edit won — text replaced, guard-processed
#: marker cleared, the chat's analysis queue re-armed), ``stale`` (the
#: target exists but a same-or-newer edit already applied — a no-op
#: that still completes the claim) or ``missing`` (the target is not
#: persisted yet — the caller retries durably, never silently drops).
EditApplyStatus = str


__all__ = [
    "AnalysisCommitRepository",
    "AnalysisTarget",
    "ChatStateRepository",
    "EditApplyStatus",
    "InMemoryAnalysisCommitRepository",
    "InMemoryChatStateRepository",
    "InMemoryIngestionRepository",
    "InMemoryMessageRepository",
    "InMemoryWaitingForMeActiveRepository",
    "InMemoryWaitingForMeResultRepository",
    "IngestionRepository",
    "MessageRepository",
    "MessageWindow",
    "WaitingForMeActiveRepository",
    "WaitingForMeResultEntry",
    "WaitingForMeResultRepository",
]


# --- MessageRepository -----------------------------------------------------


def _message_sort_key(message: Message) -> tuple[datetime, datetime, str]:
    """Deterministic total order for inbox messages (ties: created_at, id)."""
    return (
        message.timestamp,
        message.created_at or datetime.min.replace(tzinfo=timezone.utc),
        message.id,
    )


@dataclass(frozen=True)
class MessageWindow:
    messages: tuple[Message, ...]
    omitted_message_count: int = 0
    connection_ids: tuple[str, ...] = ()
    unknown_sender_count: int = 0

    @property
    def truncated(self) -> bool:
        return self.omitted_message_count > 0


@runtime_checkable
class MessageRepository(Protocol):
    """Store immutable message records with dedup."""

    async def save(self, message: Message) -> bool:
        """Insert a message. Returns ``True`` if inserted, ``False`` if duplicate."""
        ...

    async def list_for_analysis(
        self,
        *,
        user_id: str,
        chat_id: str,
        context_messages: int = 5,
        max_no_outbound: int = 20,
    ) -> list[Message]:
        """Load messages relevant for chat analysis.

        Finds the last outbound message in the chat. Returns all messages
        after it (the inbound burst that triggered analysis) plus
        ``context_messages`` messages before it for context.

        If no outbound message exists, returns the last ``max_no_outbound``
        messages.

        Ordered by timestamp ascending.
        """
        ...

    async def get_latest_inbound(
        self,
        *,
        user_id: str,
        chat_id: str,
    ) -> Message | None:
        """Get the latest inbound message for a chat, or ``None``."""
        ...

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
        chat at or before ``before`` whose inbound senders satisfy the P
        identifier contract (legacy-era raw display names are excluded —
        they are never re-transformed) with non-empty text; the monitored
        child's outbound messages are included (child attribution is
        direction-derived).
        """
        ...

    async def existing_stable_message_ids(
        self,
        *,
        connection_id: str,
        chat_id: str,
        provider_message_ids: Sequence[str],
    ) -> set[str]:
        """The subset of ids already durably committed for this chat.

        Stable-pseudonymized ingestion fast path: a redelivered event
        whose SANITIZED message already persists under the same
        connection and the PSEUDONYMIZED chat id is already committed —
        its claim can complete with no model call. The chat id is the
        discriminator: a legacy-era row (raw chat JID) never matches
        the opaque pseudonymized id, so legacy rows are never mistaken
        for stable-pseudonymized rows.
        """
        ...

    async def list_recent_for_chat(
        self,
        *,
        user_id: str,
        chat_id: str,
        limit: int = 8,
    ) -> list[Message]:
        """Return the last ``limit`` messages in chronological order."""
        ...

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
        """Return a bounded chronological local-time window and omission count.

        When ``boundary`` is set, the window ends at (inclusive) the boundary
        message's deterministic ``(timestamp, created_at, id)`` position instead
        of the ``until`` timestamp alone.
        """
        ...

    async def list_pending_for_guard(
        self,
        *,
        user_id: str,
        chat_id: str,
        limit: int,
    ) -> list[Message]:
        """Oldest-first Guard-unprocessed messages for the chat.

        Ordered by ``(timestamp, created_at, id)``; day scoping is the
        caller's concern. Empty when nothing is pending.
        """
        ...

    async def count_pending_for_guard(self, *, user_id: str, chat_id: str) -> int:
        """Count Guard-unprocessed messages for the chat (any day)."""
        ...

    async def mark_guard_processed(
        self, message_ids: list[str], *, processed_at: datetime
    ) -> int:
        """Mark messages Guard-processed. Returns the newly-marked count."""
        ...

    async def list_by_ids(
        self,
        *,
        user_id: str,
        chat_id: str,
        message_ids: set[str],
    ) -> list[Message]:
        """Return the requested messages for one authorized chat."""
        ...

    async def update_text(self, message_id: str, text: str) -> bool:
        """Update the ``text`` column of a message row.

        Used to set the transcript of an audio message after lazy
        transcription. Returns ``True`` if a row was updated.
        """
        ...


class InMemoryMessageRepository:
    """Process-local message repository backed by a dict.

    Deduplicates on ``(connection_id, provider_message_id)``.
    """

    def __init__(self) -> None:
        self._messages: dict[tuple[str, str], Message] = {}
        self._guard_processed: dict[str, datetime] = {}

    async def save(self, message: Message) -> bool:
        key = (message.connection_id, message.provider_message_id)
        if key in self._messages:
            return False
        if message.created_at is None:
            message = replace(message, created_at=datetime.now(timezone.utc))
        self._messages[key] = message
        return True

    async def list_for_analysis(
        self,
        *,
        user_id: str,
        chat_id: str,
        context_messages: int = 5,
        max_no_outbound: int = 20,
    ) -> list[Message]:
        from echo_v2.ports.whatsapp import MessageDirection

        # Filter to this chat, ordered by (timestamp, id) for determinism.
        chat_msgs = sorted(
            (
                m
                for m in self._messages.values()
                if m.user_id == user_id and m.chat_id == chat_id
            ),
            key=lambda m: (m.timestamp, m.id),
        )
        if not chat_msgs:
            return []

        # Find the last outbound message.
        last_outbound_idx: int | None = None
        for i in range(len(chat_msgs) - 1, -1, -1):
            if chat_msgs[i].direction == MessageDirection.OUTBOUND:
                last_outbound_idx = i
                break

        if last_outbound_idx is None:
            # No outbound — return last max_no_outbound messages.
            return chat_msgs[-max_no_outbound:]

        # context_messages before the outbound + the outbound + everything after.
        start = max(0, last_outbound_idx - context_messages)
        return chat_msgs[start:]

    async def get_latest_inbound(
        self,
        *,
        user_id: str,
        chat_id: str,
    ) -> Message | None:
        from echo_v2.ports.whatsapp import MessageDirection

        chat_msgs = sorted(
            (
                m
                for m in self._messages.values()
                if m.user_id == user_id
                and m.chat_id == chat_id
                and m.direction == MessageDirection.INBOUND
            ),
            key=lambda m: (m.timestamp, m.id),
        )
        return chat_msgs[-1] if chat_msgs else None

    async def list_recent_for_chat(
        self,
        *,
        user_id: str,
        chat_id: str,
        limit: int = 8,
    ) -> list[Message]:
        chat_msgs = sorted(
            (
                m
                for m in self._messages.values()
                if m.user_id == user_id and m.chat_id == chat_id
            ),
            key=lambda m: (m.timestamp, m.id),
        )
        return chat_msgs[-max(0, limit) :] if limit else []

    async def list_pseudonymized_context(
        self,
        *,
        user_id: str,
        chat_id: str,
        before: datetime,
        limit: int = 10,
    ) -> list[Message]:
        context = [
            m
            for m in self._messages.values()
            if m.user_id == user_id
            and m.chat_id == chat_id
            and m.timestamp <= before
            and m.text
            and (
                m.direction == MessageDirection.OUTBOUND
                or (
                    m.sender_name is not None
                    and PARTICIPANT_LABEL_PATTERN.fullmatch(m.sender_name)
                )
            )
        ]
        context.sort(key=lambda m: (m.timestamp, m.id))
        return context[-max(0, limit) :] if limit else []

    async def existing_stable_message_ids(
        self,
        *,
        connection_id: str,
        chat_id: str,
        provider_message_ids: Sequence[str],
    ) -> set[str]:
        wanted = set(provider_message_ids)
        return {
            message.provider_message_id
            for message in self._messages.values()
            if message.connection_id == connection_id
            and message.chat_id == chat_id
            and message.provider_message_id in wanted
        }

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
        messages = [
            message
            for message in self._messages.values()
            if message.user_id == user_id
            and message.chat_id == chat_id
            and since <= message.timestamp < until
        ]
        if boundary is not None:
            boundary_key = _message_sort_key(boundary)
            messages = [
                message
                for message in messages
                if _message_sort_key(message) <= boundary_key
            ]
        messages.sort(key=_message_sort_key)
        omitted = max(0, len(messages) - max(0, limit))
        return MessageWindow(
            messages=tuple(messages[-max(0, limit) :]) if limit else (),
            omitted_message_count=omitted,
            connection_ids=tuple(
                sorted({message.connection_id for message in messages})
            ),
            unknown_sender_count=sum(
                1
                for message in messages
                if message.direction.value == "inbound" and not message.sender_id
            ),
        )

    async def list_pending_for_guard(
        self,
        *,
        user_id: str,
        chat_id: str,
        limit: int,
    ) -> list[Message]:
        pending = sorted(
            (
                message
                for message in self._messages.values()
                if message.user_id == user_id
                and message.chat_id == chat_id
                and message.id not in self._guard_processed
            ),
            key=_message_sort_key,
        )
        return pending[: max(0, limit)]

    async def count_pending_for_guard(self, *, user_id: str, chat_id: str) -> int:
        return sum(
            1
            for message in self._messages.values()
            if message.user_id == user_id
            and message.chat_id == chat_id
            and message.id not in self._guard_processed
        )

    async def mark_guard_processed(
        self, message_ids: list[str], *, processed_at: datetime
    ) -> int:
        marked = 0
        for message_id in message_ids:
            if message_id in self._guard_processed:
                continue
            self._guard_processed[message_id] = processed_at
            marked += 1
        return marked

    async def list_by_ids(
        self,
        *,
        user_id: str,
        chat_id: str,
        message_ids: set[str],
    ) -> list[Message]:
        if not message_ids:
            return []
        return [
            message
            for message in self._messages.values()
            if message.user_id == user_id
            and message.chat_id == chat_id
            and message.id in message_ids
        ]

    async def update_text(self, message_id: str, text: str) -> bool:
        import dataclasses as _dataclasses

        for key, msg in self._messages.items():
            if msg.id == message_id:
                self._messages[key] = _dataclasses.replace(msg, text=text)
                return True
        return False


# --- ChatStateRepository ---------------------------------------------------


@runtime_checkable
class ChatStateRepository(Protocol):
    """Manage per-chat state that doubles as the analysis queue."""

    async def get(self, user_id: str, chat_id: str) -> ChatState | None:
        """Return the chat state, or ``None`` if not found."""
        ...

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
        """Atomically increment ``activity_version`` and update chat state.

        Sets ``last_message_at = observed_at``, ``last_direction = direction``,
        ``next_analysis_at = next_analysis_at``, ``chat_name = chat_name``.
        Creates the row if it doesn't exist (``activity_version = 1``).
        Returns the post-upsert state.
        """
        ...

    async def list_due(self, now: datetime, *, limit: int = 20) -> list[ChatState]:
        """Return chats ready for analysis.

        Chats where ``next_analysis_at IS NOT NULL AND next_analysis_at <= now``
        and ``activity_version > last_processed_version``, ordered by
        ``next_analysis_at``, limited to ``limit``. Direction is not
        filtered — both inbound and outbound schedule analysis.
        """
        ...

    async def list_all_for_user(self, *, user_id: str) -> list[ChatState]:
        """Return all chats for a user, ordered by ``last_message_at`` desc.

        Used by the debug analysis view to list every analyzed chat.
        """
        ...

    async def mark_processed(
        self,
        user_id: str,
        chat_id: str,
        target_version: int,
    ) -> bool:
        """Conditionally mark a chat as processed.

        Only succeeds if ``activity_version = target_version`` (the version
        hasn't changed during processing). Sets
        ``last_processed_version = target_version`` and
        ``next_analysis_at = NULL``. Returns ``True`` if updated.
        """
        ...

    async def set_chat_names(self, user_id: str, names: dict[str, str]) -> int:
        """Bulk-set display names on existing rows (chat metadata sync).

        Only rows that already exist are updated (ingestion owns row
        creation); a non-empty name replaces whatever is stored.
        Returns the number of updated rows.
        """
        ...

    async def list_users_with_unnamed_group_chats(self) -> list[str]:
        """Users with at least one group/newsletter chat lacking a name."""
        ...


# --- IngestionRepository ----------------------------------------------------


@runtime_checkable
class IngestionRepository(Protocol):
    """Atomic message insertion + chat state update.

    Combines :meth:`MessageRepository.save` and
    :meth:`ChatStateRepository.upsert_on_message` into a single
    transaction so a crash between the two can never leave a message
    without a version bump (which would cause the analysis to miss it).

    Returns ``True`` if the message was new (inserted), ``False`` if it
    was a duplicate (already existed by ``(connection_id,
    provider_message_id)``).
    """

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
        """Insert message + update exactly the selected analysis queue atomically.

        If the message is a duplicate, returns ``False`` and updates no queue.
        Otherwise exactly the selected queue is updated atomically with the
        message insert.
        """
        ...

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

        One transaction: the guarded text update (the edit wins only
        when it is STRICTLY newer — ``edited_at`` is the monotonic
        ordering key, so an out-of-order, duplicate or equal-timestamp
        edit is a ``stale`` no-op that never regresses a newer edit's
        final text and never triggers reanalysis on redelivery), the
        target's guard-processed marker is cleared (the edited message
        re-enters the pending analysis batch) and the selected analysis
        queue is re-armed (``activity_version`` incremented,
        ``next_analysis_at`` scheduled). The target is scoped to
        (user, chat, connection, provider_message_id) — an edit can
        never modify a message of another chat. Returns ``"applied"``,
        ``"stale"`` or ``"missing"`` (the caller retries durably).
        """
        ...


class InMemoryIngestionRepository:
    """In-memory :class:`IngestionRepository` backed by sub-repositories.

    Delegates to :class:`InMemoryMessageRepository` and
    :class:`InMemoryChatStateRepository`. Since in-memory operations are
    synchronous and process-local, the "atomicity" is trivial — there's
    no crash boundary. This implementation exists for test parity.
    """

    def __init__(
        self,
        message_repo: InMemoryMessageRepository,
        chat_state_repo: InMemoryChatStateRepository,
        guard_chat_state_repo: Any | None = None,
    ) -> None:
        self._message_repo = message_repo
        self._chat_state_repo = chat_state_repo
        self._guard_chat_state = guard_chat_state_repo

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
        inserted = await self._message_repo.save(message)
        if not inserted:
            return False
        if analysis_target == AnalysisTarget.WFM:
            await self._chat_state_repo.upsert_on_message(
                user_id=message.user_id,
                chat_id=message.chat_id,
                direction=direction,
                observed_at=observed_at,
                next_analysis_at=next_analysis_at,
                chat_name=chat_name,
            )
        elif analysis_target == AnalysisTarget.GUARD:
            if self._guard_chat_state is None:
                raise RuntimeError("Guard queue repository is not configured")
            await self._guard_chat_state.upsert_on_message(
                child_user_id=message.user_id,
                chat_id=message.chat_id,
                observed_at=observed_at,
                next_analysis_at=next_analysis_at or observed_at,
                pending_since=observed_at,
                next_analysis_reason=guard_schedule_reason,
                chat_name=chat_name,
                connection_id=connection_id or message.connection_id,
                is_group=message.chat_id.endswith("@g.us"),
            )
        return True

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
        import dataclasses as _dataclasses

        key = (connection_id, provider_message_id)
        target = self._message_repo._messages.get(key)
        if (
            target is None
            or (chat_id is not None and target.chat_id != chat_id)
            or (user_id is not None and target.user_id != user_id)
        ):
            return "missing"
        if target.edited_at is not None and target.edited_at >= edited_at:
            return "stale"
        updated = _dataclasses.replace(target, text=text, edited_at=edited_at)
        self._message_repo._messages[key] = updated
        # The edited message re-enters the pending analysis batch.
        self._message_repo._guard_processed.pop(target.id, None)
        edited_observed_at = edited_at
        if analysis_target == AnalysisTarget.GUARD:
            if self._guard_chat_state is None:
                raise RuntimeError("Guard queue repository is not configured")
            await self._guard_chat_state.upsert_on_message(
                child_user_id=target.user_id,
                chat_id=target.chat_id,
                observed_at=edited_observed_at,
                next_analysis_at=next_analysis_at or edited_observed_at,
                pending_since=edited_observed_at,
                next_analysis_reason=guard_schedule_reason,
                chat_name=None,
                connection_id=connection_id,
                is_group=target.chat_id.endswith("@g.us"),
            )
        else:
            await self._chat_state_repo.upsert_on_message(
                user_id=target.user_id,
                chat_id=target.chat_id,
                direction=target.direction,
                observed_at=edited_observed_at,
                next_analysis_at=next_analysis_at,
                chat_name=None,
            )
        return "applied"


class InMemoryChatStateRepository:
    """Process-local chat state repository backed by a dict."""

    def __init__(self) -> None:
        self._chats: dict[tuple[str, str], ChatState] = {}

    async def get(self, user_id: str, chat_id: str) -> ChatState | None:
        return self._chats.get((user_id, chat_id))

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
        key = (user_id, chat_id)
        existing = self._chats.get(key)
        if existing is None:
            chat = ChatState(
                user_id=user_id,
                chat_id=chat_id,
                activity_version=1,
                last_message_at=observed_at,
                last_direction=direction,
                next_analysis_at=next_analysis_at,
                last_processed_version=0,
                chat_name=chat_name,
            )
        elif observed_at >= existing.last_message_at:
            chat = ChatState(
                user_id=user_id,
                chat_id=chat_id,
                activity_version=existing.activity_version + 1,
                last_message_at=observed_at,
                last_direction=direction,
                next_analysis_at=next_analysis_at,
                last_processed_version=existing.last_processed_version,
                chat_name=chat_name or existing.chat_name,
            )
        else:
            chat = existing
        self._chats[key] = chat
        return chat

    async def list_due(self, now: datetime, *, limit: int = 20) -> list[ChatState]:
        due = [
            chat
            for chat in self._chats.values()
            if chat.next_analysis_at is not None
            and chat.next_analysis_at <= now
            and chat.activity_version > chat.last_processed_version
        ]
        due.sort(
            key=lambda c: (
                c.next_analysis_at or datetime.min.replace(tzinfo=timezone.utc)
            )
        )
        return due[:limit]

    async def list_all_for_user(self, *, user_id: str) -> list[ChatState]:
        chats = [chat for chat in self._chats.values() if chat.user_id == user_id]
        chats.sort(key=lambda c: c.last_message_at, reverse=True)
        return chats

    async def mark_processed(
        self,
        user_id: str,
        chat_id: str,
        target_version: int,
    ) -> bool:
        key = (user_id, chat_id)
        existing = self._chats.get(key)
        if existing is None:
            return False
        if existing.activity_version != target_version:
            return False
        self._chats[key] = ChatState(
            user_id=existing.user_id,
            chat_id=existing.chat_id,
            activity_version=existing.activity_version,
            last_message_at=existing.last_message_at,
            last_direction=existing.last_direction,
            next_analysis_at=None,
            last_processed_version=target_version,
        )
        return True

    async def set_chat_names(self, user_id: str, names: dict[str, str]) -> int:
        updated = 0
        for chat_id, name in names.items():
            key = (user_id, chat_id)
            existing = self._chats.get(key)
            if existing is None:
                continue
            self._chats[key] = replace(existing, chat_name=name)
            updated += 1
        return updated

    async def list_users_with_unnamed_group_chats(self) -> list[str]:
        users = {
            chat.user_id
            for chat in self._chats.values()
            if chat.chat_id.endswith(("@g.us", "@newsletter")) and not chat.chat_name
        }
        return sorted(users)


# Structural checks: in-memory impls satisfy the protocols.
_msg_repo: MessageRepository = InMemoryMessageRepository()
_chat_repo: ChatStateRepository = InMemoryChatStateRepository()


# --- WaitingForMeResultRepository -------------------------------------------


@dataclass(frozen=True)
class WaitingForMeResultEntry:
    """A result row with DB metadata — used by the debug analysis view.

    Wraps :class:`WaitingForMeResult` with the fields the domain model
    strips (row id, chat_id, created_at) so the debug view can display
    all results across all chats for a user.
    """

    id: str
    chat_id: str
    created_at: datetime
    result: WaitingForMeResult


@runtime_checkable
class WaitingForMeResultRepository(Protocol):
    """Store immutable WaitingForMe analysis results."""

    async def save(
        self,
        *,
        user_id: str,
        chat_id: str,
        result: WaitingForMeResult,
    ) -> str:
        """Insert a result row. One row per analysis run. Returns the row ID."""
        ...

    async def get_by_id(self, result_id: str) -> WaitingForMeResult | None:
        """Fetch a single result by row ID. Returns ``None`` if not found."""
        ...

    async def list_recent(
        self,
        *,
        user_id: str,
        chat_id: str,
        limit: int = 10,
    ) -> list[WaitingForMeResult]:
        """Return recent results for a chat, newest first."""
        ...

    async def list_all_for_user(
        self,
        *,
        user_id: str,
        limit: int = 500,
    ) -> list[WaitingForMeResultEntry]:
        """Return all results for a user across all chats, newest first.

        Used by the debug analysis view to show every LLM analysis result.
        """
        ...


class InMemoryWaitingForMeResultRepository:
    """Process-local result repository backed by a list."""

    def __init__(self) -> None:
        self._results: list[tuple[str, str, str, datetime, WaitingForMeResult]] = []

    async def save(
        self,
        *,
        user_id: str,
        chat_id: str,
        result: WaitingForMeResult,
    ) -> str:
        import uuid

        row_id = str(uuid.uuid4())
        self._results.append(
            (user_id, chat_id, row_id, datetime.now(timezone.utc), result)
        )
        return row_id

    async def get_by_id(self, result_id: str) -> WaitingForMeResult | None:
        for _uid, _cid, rid, _ts, result in self._results:
            if rid == result_id:
                return result
        return None

    async def list_recent(
        self,
        *,
        user_id: str,
        chat_id: str,
        limit: int = 10,
    ) -> list[WaitingForMeResult]:
        matching = [
            r
            for (uid, cid, _rid, _ts, r) in self._results
            if uid == user_id and cid == chat_id
        ]
        return list(reversed(matching))[:limit]

    async def list_all_for_user(
        self,
        *,
        user_id: str,
        limit: int = 500,
    ) -> list[WaitingForMeResultEntry]:
        matching = [
            WaitingForMeResultEntry(id=rid, chat_id=cid, created_at=ts, result=r)
            for (uid, cid, rid, ts, r) in self._results
            if uid == user_id
        ]
        matching.sort(key=lambda e: e.created_at, reverse=True)
        return matching[:limit]


_wfm_repo: WaitingForMeResultRepository = InMemoryWaitingForMeResultRepository()


# --- WaitingForMeActiveRepository -------------------------------------------


@runtime_checkable
class WaitingForMeActiveRepository(Protocol):
    """Manage the current active WaitingForMe state — one row per chat."""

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
        """Insert or update the active state for a chat.

        On conflict (row already exists for this chat): update
        ``target_version``, ``result_id``, and ``updated_at``. Preserve
        the existing ``waiting_since`` and ``notified_at`` — the caller
        passes the *original* values, but the repository keeps whatever
        is already stored so the caller doesn't need to read first.

        Also resets ``acknowledged_at`` to ``None`` on conflict (a new
        analysis version means the user hasn't acknowledged this version).

        Returns the surrogate ``id`` of the active row.
        """
        ...

    async def delete(self, *, user_id: str, chat_id: str) -> bool:
        """Delete the active state. Returns ``True`` if a row was deleted."""
        ...

    async def delete_if_version(
        self,
        *,
        active_id: str,
        user_id: str,
        target_version: int,
    ) -> WaitingForMeActive | None:
        """Atomically delete if ``id``, ``user_id`` and ``target_version`` match.

        Returns the deleted :class:`WaitingForMeActive` if the delete
        succeeded (version matched), or ``None`` if 0 rows were deleted
        (row not found, wrong owner, or version mismatch). The caller
        can follow up with :meth:`get_by_id` to distinguish stale from
        not_found.
        """
        ...

    async def get(
        self,
        *,
        user_id: str,
        chat_id: str,
    ) -> WaitingForMeActive | None:
        """Get the current active state for a chat, or ``None``."""
        ...

    async def get_by_id(self, active_id: str) -> WaitingForMeActive | None:
        """Get an active state by its surrogate ``id``, or ``None``."""
        ...

    async def list_active(
        self,
        *,
        user_id: str,
        current_versions: dict[str, int],
    ) -> list[WaitingForMeActive]:
        """List active states where ``target_version`` matches the current
        ``activity_version`` for that chat.

        Args:
            user_id: The user whose active states to list.
            current_versions: A mapping of ``chat_id → activity_version``
                from the ``chats`` table. Only rows whose
                ``target_version`` matches are returned.
        """
        ...

    async def list_all_for_user(self, *, user_id: str) -> list[WaitingForMeActive]:
        """List all active states for a user, regardless of version match.

        The caller is responsible for checking ``target_version`` against
        ``chats.activity_version`` if needed.
        """
        ...

    async def acknowledge(
        self,
        *,
        user_id: str,
        chat_id: str,
        acknowledged_at: datetime,
    ) -> bool:
        """Set ``acknowledged_at`` on the active item. Returns ``True`` if
        a row was updated."""
        ...

    async def snooze(
        self,
        *,
        user_id: str,
        chat_id: str,
        snoozed_until: datetime,
    ) -> bool:
        """Set ``snoozed_until`` on the active item. Returns ``True`` if
        a row was updated."""
        ...

    async def apply_if_version(
        self,
        *,
        active_id: str,
        user_id: str,
        target_version: int,
        mutate: dict[str, Any],
    ) -> bool:
        """Conditionally apply a mutation only if the row matches the
        given ``user_id`` and ``target_version``.

        Args:
            active_id: The surrogate ``id`` of the active row.
            user_id: The owner of the row (ownership check).
            target_version: The version the caller expects (staleness check).
            mutate: A dict of column → value to SET (e.g.
                ``{"acknowledged_at": now}`` or ``{"snoozed_until": t}``).

        Returns ``True`` if a row was updated (version matched), ``False``
        if the row was not found or the version was stale.

        This is an atomic conditional write — no race window between
        validation and mutation.
        """
        ...


class InMemoryWaitingForMeActiveRepository:
    """Process-local active state repository backed by a dict."""

    def __init__(self) -> None:
        self._rows: dict[tuple[str, str], WaitingForMeActive] = {}
        self._by_id: dict[str, tuple[str, str]] = {}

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
        import uuid

        key = (user_id, chat_id)
        existing = self._rows.get(key)
        if existing is not None:
            # Preserve waiting_since, notified_at, snoozed_until.
            # Reset acknowledged_at — a new analysis version means the
            # user hasn't acknowledged this version yet.
            new_id = existing.id
            self._rows[key] = WaitingForMeActive(
                id=new_id,
                user_id=user_id,
                chat_id=chat_id,
                target_version=target_version,
                result_id=result_id,
                waiting_since=existing.waiting_since,
                notified_at=existing.notified_at,
                acknowledged_at=None,
                snoozed_until=existing.snoozed_until,
            )
        else:
            new_id = str(uuid.uuid4())
            self._rows[key] = WaitingForMeActive(
                id=new_id,
                user_id=user_id,
                chat_id=chat_id,
                target_version=target_version,
                result_id=result_id,
                waiting_since=waiting_since,
                notified_at=notified_at,
            )
            self._by_id[new_id] = key
        return new_id

    async def delete(self, *, user_id: str, chat_id: str) -> bool:
        key = (user_id, chat_id)
        if key in self._rows:
            row = self._rows.pop(key)
            self._by_id.pop(row.id, None)
            return True
        return False

    async def delete_if_version(
        self,
        *,
        active_id: str,
        user_id: str,
        target_version: int,
    ) -> WaitingForMeActive | None:
        row = self._rows.get(self._by_id.get(active_id, ("", "")))
        if (
            row is not None
            and row.user_id == user_id
            and row.target_version == target_version
        ):
            key = (row.user_id, row.chat_id)
            self._rows.pop(key, None)
            self._by_id.pop(row.id, None)
            return row
        return None

    async def get(
        self,
        *,
        user_id: str,
        chat_id: str,
    ) -> WaitingForMeActive | None:
        return self._rows.get((user_id, chat_id))

    async def get_by_id(self, active_id: str) -> WaitingForMeActive | None:
        key = self._by_id.get(active_id)
        if key is None:
            return None
        return self._rows.get(key)

    async def list_active(
        self,
        *,
        user_id: str,
        current_versions: dict[str, int],
    ) -> list[WaitingForMeActive]:
        return [
            row
            for (uid, _cid), row in self._rows.items()
            if uid == user_id
            and current_versions.get(row.chat_id) == row.target_version
        ]

    async def list_all_for_user(self, *, user_id: str) -> list[WaitingForMeActive]:
        return [row for (uid, _cid), row in self._rows.items() if uid == user_id]

    async def acknowledge(
        self,
        *,
        user_id: str,
        chat_id: str,
        acknowledged_at: datetime,
    ) -> bool:
        key = (user_id, chat_id)
        existing = self._rows.get(key)
        if existing is None:
            return False
        self._rows[key] = WaitingForMeActive(
            id=existing.id,
            user_id=existing.user_id,
            chat_id=existing.chat_id,
            target_version=existing.target_version,
            result_id=existing.result_id,
            waiting_since=existing.waiting_since,
            notified_at=existing.notified_at,
            acknowledged_at=acknowledged_at,
            snoozed_until=existing.snoozed_until,
        )
        return True

    async def snooze(
        self,
        *,
        user_id: str,
        chat_id: str,
        snoozed_until: datetime,
    ) -> bool:
        key = (user_id, chat_id)
        existing = self._rows.get(key)
        if existing is None:
            return False
        self._rows[key] = WaitingForMeActive(
            id=existing.id,
            user_id=existing.user_id,
            chat_id=existing.chat_id,
            target_version=existing.target_version,
            result_id=existing.result_id,
            waiting_since=existing.waiting_since,
            notified_at=existing.notified_at,
            acknowledged_at=existing.acknowledged_at,
            snoozed_until=snoozed_until,
        )
        return True

    async def list_expired_snoozes(
        self,
        *,
        now: datetime,
        limit: int = 50,
    ) -> list[WaitingForMeActive]:
        return [
            row
            for row in self._rows.values()
            if row.snoozed_until is not None and row.snoozed_until <= now
        ][:limit]

    async def clear_snooze(
        self,
        *,
        user_id: str,
        chat_id: str,
    ) -> bool:
        key = (user_id, chat_id)
        existing = self._rows.get(key)
        if existing is None:
            return False
        self._rows[key] = WaitingForMeActive(
            id=existing.id,
            user_id=existing.user_id,
            chat_id=existing.chat_id,
            target_version=existing.target_version,
            result_id=existing.result_id,
            waiting_since=existing.waiting_since,
            notified_at=existing.notified_at,
            acknowledged_at=existing.acknowledged_at,
            snoozed_until=None,
        )
        return True

    async def apply_if_version(
        self,
        *,
        active_id: str,
        user_id: str,
        target_version: int,
        mutate: dict[str, Any],
    ) -> bool:
        """Atomically apply a mutation if version matches."""
        key = self._by_id.get(active_id)
        if key is None:
            return False
        existing = self._rows.get(key)
        if existing is None or existing.user_id != user_id:
            return False
        if existing.target_version != target_version:
            return False
        # Apply mutation by rebuilding the dataclass.
        from dataclasses import replace

        self._rows[key] = replace(existing, **mutate)
        return True


_wfm_active_repo: WaitingForMeActiveRepository = InMemoryWaitingForMeActiveRepository()


# --- AnalysisCommitRepository -----------------------------------------------


@runtime_checkable
class AnalysisCommitRepository(Protocol):
    """Atomically commit an analysis result if the chat version is still current.

    This is the single transaction boundary for analysis persistence. It
    replaces the old pattern where ``ChatAnalysisProcessor`` saved the
    result and updated active state, and only afterward did the worker
    check whether the version had changed — allowing stale results to be
    persisted.

    The implementation must:

    1. Lock the chat row (``SELECT ... FOR UPDATE`` in Postgres, or the
       equivalent in-memory read).
    2. Compare ``activity_version`` to ``target_version``.
    3. If different (or the chat disappeared), return ``stale`` or
       ``missing`` without writing anything.
    4. If same: insert the result, upsert/delete active state, mark the
       chat processed, and commit — all in one transaction.
    """

    async def commit_if_current(
        self,
        *,
        user_id: str,
        chat_id: str,
        target_version: int,
        analysis: PreparedAnalysis,
    ) -> AnalysisCommitOutcome: ...


class InMemoryAnalysisCommitRepository:
    """In-memory implementation of :class:`AnalysisCommitRepository`.

    Composes three existing in-memory repositories. The "lock" is a
    no-op (single-threaded async), but the version check and conditional
    write logic mirrors the Postgres implementation.
    """

    def __init__(
        self,
        chat_state_repo: ChatStateRepository,
        result_repo: WaitingForMeResultRepository,
        active_repo: WaitingForMeActiveRepository,
    ) -> None:
        self._chat_state = chat_state_repo
        self._results = result_repo
        self._active = active_repo

    async def commit_if_current(
        self,
        *,
        user_id: str,
        chat_id: str,
        target_version: int,
        analysis: PreparedAnalysis,
    ) -> AnalysisCommitOutcome:
        from dataclasses import replace
        from datetime import datetime, timezone

        # 1. Read chat state (in-memory: no lock needed).
        chat = await self._chat_state.get(user_id, chat_id)
        if chat is None:
            return AnalysisCommitOutcome(status="missing", result_id=None)

        # 2. Version check.
        if chat.activity_version != target_version:
            return AnalysisCommitOutcome(status="stale", result_id=None)

        # 3. Insert result (merge conversation_snapshot).
        result_to_save = replace(
            analysis.result,
            conversation_snapshot=analysis.conversation_snapshot,
        )
        result_id = await self._results.save(
            user_id=user_id,
            chat_id=chat_id,
            result=result_to_save,
        )

        # 4. Manage active state.
        if result_to_save.decision == WaitingForMeDecision.WAITING_FOR_ME:
            existing = await self._active.get(user_id=user_id, chat_id=chat_id)
            now = datetime.now(timezone.utc)
            await self._active.upsert(
                user_id=user_id,
                chat_id=chat_id,
                target_version=target_version,
                result_id=result_id,
                waiting_since=existing.waiting_since if existing else now,
                notified_at=existing.notified_at if existing else None,
            )
        else:
            await self._active.delete(user_id=user_id, chat_id=chat_id)

        # 5. Mark processed.
        await self._chat_state.mark_processed(user_id, chat_id, target_version)

        return AnalysisCommitOutcome(status="committed", result_id=result_id)


_commit_repo: AnalysisCommitRepository = InMemoryAnalysisCommitRepository(
    InMemoryChatStateRepository(),
    InMemoryWaitingForMeResultRepository(),
    InMemoryWaitingForMeActiveRepository(),
)
