"""Build Guard inputs from persisted messages without exposing identities to the LLM."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from echo_v2.domain.chat import Message
from echo_v2.domain.guard_simple import (
    SimpleConversation,
    SimpleConversationMessage,
)
from echo_v2.persistence.chat_repositories import MessageRepository
from echo_v2.services.guard_analyzer import GuardAnalysisInput, GuardMessage
from echo_v2.services.media_enrichment import MediaEnrichmentService

_logger = logging.getLogger("echo_v2.services.guard_conversation")

__all__ = [
    "GuardConversation",
    "GuardConversationBuilder",
    "ParticipantDiagnostic",
    "SimpleGuardConversationBuilder",
]


@dataclass(frozen=True)
class ParticipantDiagnostic:
    canonical_id: str
    role: str
    display_name: str | None = None


@dataclass(frozen=True)
class GuardConversation:
    input: GuardAnalysisInput
    participant_diagnostics: tuple[ParticipantDiagnostic, ...] = ()
    connection_id: str = ""
    latest_message_at: datetime | None = None


class GuardConversationBuilder:
    def __init__(
        self, message_repo: MessageRepository, *, max_messages: int = 100
    ) -> None:
        self._messages = message_repo
        self._max_messages = max_messages

    async def build(
        self,
        *,
        child_user_id: str,
        chat_id: str,
        expected_connection_id: str | None = None,
    ) -> GuardConversation:
        messages = await self._messages.list_recent_for_chat(
            user_id=child_user_id,
            chat_id=chat_id,
            limit=self._max_messages,
        )
        connections = {message.connection_id for message in messages}
        if expected_connection_id is not None:
            connections.add(expected_connection_id)
        if len(connections) != 1:
            raise ValueError(
                f"Guard chat {child_user_id}/{chat_id} has inconsistent connections: "
                f"{sorted(connections)}"
            )
        connection_id = next(iter(connections))

        participant_ids = sorted(
            {
                message.sender_id
                for message in messages
                if message.direction.value == "inbound" and message.sender_id
            }
        )
        role_by_sender = {
            sender_id: ("other" if index == 0 else f"other_{index + 1}")
            for index, sender_id in enumerate(participant_ids)
        }
        unknown_index = 0
        diagnostics: list[ParticipantDiagnostic] = []
        guard_messages: list[GuardMessage] = []
        for message in messages:
            if message.direction.value == "outbound":
                role = "child"
            elif message.sender_id:
                role = role_by_sender[message.sender_id]
            else:
                unknown_index += 1
                role = f"unknown_participant_{unknown_index}"
            if message.sender_id:
                diagnostics.append(
                    ParticipantDiagnostic(message.sender_id, role, message.sender_name)
                )
            guard_messages.append(
                GuardMessage(
                    id=message.id,
                    sender=role,
                    text=message.text or "",
                )
            )

        return GuardConversation(
            input=GuardAnalysisInput(
                child_id=child_user_id,
                chat_id=chat_id,
                messages=tuple(guard_messages),
            ),
            participant_diagnostics=tuple(diagnostics),
            connection_id=connection_id,
            latest_message_at=max(
                (message.timestamp for message in messages), default=None
            ),
        )


class SimpleGuardConversationBuilder:
    """Build a child-aware, bounded, day-scoped Baseline B context.

    Selects up to ``max_new_messages`` oldest Guard-unprocessed messages
    (the batch), cuts the batch at the first local-day change (one calendar
    day per analysis — no cross-day context mixing), and loads up to
    ``max_messages`` chronological messages of that day ending at the last
    selected message (the boundary), including previously processed
    messages of the same day.
    """

    def __init__(
        self,
        message_repo: MessageRepository,
        *,
        max_messages: int = 50,
        max_new_messages: int = 40,
        enrichment_service: MediaEnrichmentService | None = None,
    ) -> None:
        if max_messages < 1:
            raise ValueError("max_messages must be positive")
        if max_new_messages < 1:
            raise ValueError("max_new_messages must be positive")
        if max_new_messages > max_messages:
            raise ValueError("max_new_messages must not exceed max_messages")
        self._messages = message_repo
        self._max_messages = max_messages
        self._max_new_messages = max_new_messages
        self._enrichment = enrichment_service

    async def build(
        self,
        *,
        child_user_id: str,
        child_name: str,
        connection_id: str,
        chat_id: str,
        timezone_name: str,
        as_of: datetime,
    ) -> SimpleConversation:
        zone = _zone_or_fallback(timezone_name)
        observed_at = _aware_utc(as_of)
        selected = await self._messages.list_pending_for_guard(
            user_id=child_user_id,
            chat_id=chat_id,
            limit=self._max_new_messages,
        )
        if not selected:
            return SimpleConversation(
                child_user_id=child_user_id,
                child_name=child_name,
                chat_id=chat_id,
                chat_type="group" if chat_id.endswith("@g.us") else "private",
                connection_id=connection_id,
                timezone=zone.key,
                window_start=observed_at,
                window_end=observed_at,
                monitored_child_role="child",
            )
        batch = _same_day_prefix(selected, zone)
        boundary = batch[-1]
        batch_day = _local_date(batch[0], zone)
        local_start = datetime.combine(batch_day, time.min, tzinfo=zone)
        local_end = datetime.combine(
            batch_day + timedelta(days=1), time.min, tzinfo=zone
        )
        window_start = local_start.astimezone(timezone.utc)
        window_end = _aware_utc(boundary.timestamp)
        window = await self._messages.list_for_chat_window(
            user_id=child_user_id,
            chat_id=chat_id,
            since=window_start,
            until=local_end.astimezone(timezone.utc),
            limit=self._max_messages,
            boundary=boundary,
        )
        messages = list(window.messages)
        _logger.info(
            "guard conversation window child_user_id=%s chat_id=%s count=%d truncated=%s pending=%d batch=%d day=%s",
            child_user_id,
            chat_id,
            len(messages),
            window.truncated,
            len(selected),
            len(batch),
            batch_day.isoformat(),
        )
        enriched = (
            await self._enrichment.enrich(messages)
            if self._enrichment is not None
            else None
        )
        enriched_by_id = {item.message.id: item for item in enriched or ()}
        connections = set(window.connection_ids)
        identity_reasons: list[str] = []
        if any(connection != connection_id for connection in connections):
            identity_reasons.append(
                "message connection does not match monitored connection"
            )
        if window.unknown_sender_count:
            identity_reasons.append("inbound sender attribution is missing")

        participant_ids = sorted(
            {
                message.sender_id
                for message in messages
                if message.direction.value == "inbound" and message.sender_id
            }
        )
        role_by_sender = {
            sender_id: ("other" if index == 0 else f"other_{index + 1}")
            for index, sender_id in enumerate(participant_ids)
        }
        unknown_index = 0
        simple_messages: list[SimpleConversationMessage] = []
        for message in messages:
            if message.direction.value == "outbound":
                role = "child"
            elif message.sender_id:
                role = role_by_sender[message.sender_id]
            else:
                unknown_index += 1
                role = f"unknown_participant_{unknown_index}"
                identity_reasons.append("inbound sender attribution is missing")
            enriched_message = enriched_by_id.get(message.id)
            simple_messages.append(
                SimpleConversationMessage(
                    id=message.id,
                    sender=role,
                    text=(
                        enriched_message.effective_text
                        if enriched_message
                        else message.text or ""
                    ),
                    timestamp=message.timestamp,
                    enrichment_version=(
                        enriched_message.enrichment.enrichment_version
                        if enriched_message and enriched_message.enrichment
                        else None
                    ),
                    enrichment_status=(
                        enriched_message.enrichment.status.value
                        if enriched_message and enriched_message.enrichment
                        else None
                    ),
                    enrichment_error=(
                        enriched_message.enrichment.error
                        if enriched_message and enriched_message.enrichment
                        else None
                    ),
                    next_retry_at=(
                        enriched_message.enrichment.next_retry_at
                        or enriched_message.enrichment.lease_expires_at
                        if enriched_message and enriched_message.enrichment
                        else None
                    ),
                )
            )

        return SimpleConversation(
            child_user_id=child_user_id,
            child_name=child_name,
            chat_id=chat_id,
            chat_type="group" if chat_id.endswith("@g.us") else "private",
            connection_id=connection_id,
            timezone=zone.key,
            window_start=window_start,
            window_end=window_end,
            monitored_child_role="child",
            chat_name=next(
                (
                    message.chat_name
                    for message in reversed(messages)
                    if message.chat_name
                ),
                chat_id,
            ),
            messages=tuple(simple_messages),
            truncated=window.truncated,
            omitted_message_count=window.omitted_message_count,
            identity_verified=not identity_reasons,
            identity_reason="; ".join(dict.fromkeys(identity_reasons)) or None,
            pending_message_ids=tuple(message.id for message in batch),
        )


def _local_date(message: Message, zone: ZoneInfo) -> date:
    return _aware_utc(message.timestamp).astimezone(zone).date()


def _same_day_prefix(messages: list[Message], zone: ZoneInfo) -> list[Message]:
    """Cut the selection at the first local-day change (chronological batches)."""
    day = _local_date(messages[0], zone)
    batch: list[Message] = []
    for message in messages:
        if _local_date(message, zone) != day:
            break
        batch.append(message)
    return batch


def _aware_utc(value: datetime) -> datetime:
    return (
        value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
    ).astimezone(timezone.utc)


def _zone_or_fallback(value: str) -> ZoneInfo:
    try:
        return ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo("Asia/Jerusalem")
