"""Chat ingestion domain models.

Two domain objects back the chat ingestion + analysis queue:

* :class:`Message` — an immutable record of a single WhatsApp message
  (inbound or outbound) stored once and deduplicated by
  ``(connection_id, provider_message_id)``.

* :class:`ChatState` — the compact per-chat state that doubles as the
  analysis queue. ``activity_version`` increments on every new message;
  ``next_analysis_at`` is set to ``now + quiet_period`` on inbound and
  ``NULL`` on outbound (cancelling any pending analysis). The worker
  polls chats where ``next_analysis_at`` has passed, processes them,
  and commits the result only if ``activity_version`` is unchanged
  (conditional ``mark_processed``).

These are **not** the full ConversationService models (roadmap §9.1,
Step 2). They are the minimal state needed for the ingestion + queue
mechanism.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum

from echo_v2.ports.whatsapp import MessageDirection, MessageSource

__all__ = [
    "ChatState",
    "Message",
]


class ChatAnalysisStatus(Enum):
    """Lifecycle state of a chat analysis job (for future use)."""

    PENDING = "pending"
    PROCESSING = "processing"


@dataclass
class Message:
    """An immutable record of a single WhatsApp message.

    Deduplicated by ``(connection_id, provider_message_id)`` — a
    duplicate webhook delivery of the same message is a no-op.

    ``sender_id`` is ``None`` for now; the Green adapter does not yet
    extract the actual sender in group chats. A follow-up will add
    ``sender_id`` to :class:`ProviderMessageEvent` for group support.
    """

    id: str
    user_id: str
    connection_id: str
    chat_id: str
    provider_message_id: str
    direction: MessageDirection
    sender_id: str | None
    source: MessageSource | None = None
    sender_name: str | None = None
    chat_name: str | None = None
    timestamp: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    message_type: str = "text"
    text: str | None = None
    media_reference: str | None = None
    media_download_url: str | None = None
    media_mime_type: str | None = None
    media_file_name: str | None = None
    media_size: int | None = None
    created_at: datetime | None = None
    # The WhatsApp edit timestamp of the last applied bot MESSAGE_EDIT
    # (ordering guard: an older or duplicate edit never regresses a
    # newer edit's final text). None = never edited.
    edited_at: datetime | None = None


@dataclass
class ChatState:
    """Compact per-chat state that also serves as the analysis queue.

    ``activity_version`` increments when a new message advances the chat
    head. ``next_analysis_at`` is set to the latest provider message
    timestamp plus the quiet period for both inbound and outbound messages.
    Older out-of-order messages are persisted but do not move the chat head.
    The worker polls chats where ``next_analysis_at <= now()`` and
    ``activity_version > last_processed_version``.

    ``last_message_at`` is the provider-reported timestamp of the latest
    message, not ingestion/consumption time.
    """

    user_id: str
    chat_id: str
    activity_version: int
    last_message_at: datetime
    last_direction: MessageDirection
    next_analysis_at: datetime | None
    last_processed_version: int
    chat_name: str | None = None
