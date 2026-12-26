"""Build Guard inputs from persisted messages without exposing identities to the LLM."""

from __future__ import annotations

import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from echo_v2.domain.chat import Message
from echo_v2.domain.guard_simple import (
    SimpleConversation,
    SimpleConversationMessage,
)
from echo_v2.persistence.chat_repositories import MessageRepository
from echo_v2.persistence.guard_simple_repositories import (
    GuardProcessingIntegrityError,
)
from echo_v2.services.guard_analyzer import GuardAnalysisInput, GuardMessage
from echo_v2.services.media_enrichment import MediaEnrichmentService

_logger = logging.getLogger("echo_v2.services.guard_conversation")

__all__ = [
    "GUARD_IDENTITY_MODES",
    "IDENTITY_MODE_LEGACY",
    "IDENTITY_MODE_STABLE_PSEUDONYMIZED",
    "PARTICIPANT_ID_PATTERN",
    "GuardConversation",
    "GuardConversationBuilder",
    "ParticipantDiagnostic",
    "SimpleGuardConversationBuilder",
    "resolve_sender_labels",
    "validate_identity_mode",
]

#: Participant-identity handling modes (``GUARD_IDENTITY_MODE``).
#: ``legacy`` (the default) keeps the existing label derivation exactly;
#: ``stable_pseudonymized`` treats the incoming persisted identities as
#: authoritative and passes them through verbatim — no alias generation,
#: no renumbering, no disambiguation suffixes (Phase 1 of the
#: pseudonymization architecture: the pipeline is prepared for upstream
#: pseudonymization, which lands in Phase 2).
IDENTITY_MODE_LEGACY = "legacy"
IDENTITY_MODE_STABLE_PSEUDONYMIZED = "stable_pseudonymized"
GUARD_IDENTITY_MODES = (IDENTITY_MODE_LEGACY, IDENTITY_MODE_STABLE_PSEUDONYMIZED)

#: The stable-identity participant contract — the P identifier shape
#: the pinned cognitive runtime enforces on Universal/Cognitive inputs
#: (``P[1-9][0-9]{0,3}``). Stable-mode identities must match it before
#: any label reaches a model input, so raw phone numbers, JIDs and LIDs
#: can never leak through the analysis pipeline.
PARTICIPANT_ID_PATTERN = re.compile(r"P[1-9][0-9]{0,3}")


def validate_identity_mode(identity_mode: str) -> str:
    """Validate a participant-identity mode; raise ``ValueError`` otherwise."""
    if identity_mode not in GUARD_IDENTITY_MODES:
        raise ValueError(
            f"Unsupported guard identity mode: {identity_mode!r} "
            f"(expected one of {', '.join(GUARD_IDENTITY_MODES)})"
        )
    return identity_mode


def _stable_participant_identity(message: Message) -> str:
    """The authoritative incoming identity for one inbound message.

    Stable mode trusts ONLY the persisted ``sender_name`` — the upstream
    pseudonymization layer's contract — and enforces the P identifier
    contract before any label can reach a model input. A missing or
    invalid identity (blank name, raw phone number, JID, LID or any
    other non-contract string) fails the batch through the existing
    processing-integrity mechanism — before any analyzer call, with
    nothing persisted. The error never embeds the raw value (no leakage
    through logs, exceptions, telemetry or AI tracing), and no
    alternative identifier is ever generated.
    """
    identity = (message.sender_name or "").strip()
    if not PARTICIPANT_ID_PATTERN.fullmatch(identity):
        raise GuardProcessingIntegrityError(
            "stable_pseudonymized identity mode requires a valid "
            f"P-format participant identifier on message {message.id} "
            "(missing or non-contract identity)"
        )
    return identity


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


def resolve_sender_labels(
    messages: Sequence[Message],
    child_name: str,
    *,
    identity_mode: str = IDENTITY_MODE_LEGACY,
) -> list[tuple[str, bool]]:
    """Resolve the LLM-facing sender label and monitored-child flag per message.

    Labels are actual participant display names when available — per
    participant, the first non-empty chronological ``sender_name`` in the
    window (append-stable as the window grows). The pre-existing
    pseudonymous aliases remain the deterministic fallback: ``other`` /
    ``other_N`` indexed over all inbound ``sender_id``s (sorted), and
    ``unknown_participant_N`` for unattributed inbound messages.

    Distinct non-child participants that resolve to the same display name
    are disambiguated with a ``" (2)"`` suffix in chronological
    first-appearance order (the suffix decorates the real name; it is
    append-stable within the window). The monitored child always keeps the
    plain configured name (or ``child`` when unavailable): a same-named
    other participant may share the child's name string without ambiguity,
    because child attribution is the ``is_monitored_child`` flag — derived
    from message direction (outbound on the monitored connection), never
    from name comparison.

    ``identity_mode='stable_pseudonymized'`` disables every derivation
    above: each inbound message's persisted ``sender_name`` is the
    authoritative identity and passes through verbatim — no alias
    generation, no renumbering, no disambiguation suffixes, no fallback
    to the raw ``sender_id`` — so an upstream pseudonym (e.g. ``P7``)
    stays ``P7`` regardless of window composition or participant order.
    Every stable-mode identity must match the P identifier contract
    (:data:`PARTICIPANT_ID_PATTERN`); a missing or invalid identity
    raises :class:`GuardProcessingIntegrityError` BEFORE any analyzer
    call (the existing processing-integrity failure mechanism — nothing
    persisted, no model invoked, no raw value in the error). The
    monitored-child label and the direction-derived flag are unchanged
    (monitored-child identification is preserved in both modes).
    """
    child_label = child_name.strip() or "child"
    validate_identity_mode(identity_mode)
    if identity_mode == IDENTITY_MODE_STABLE_PSEUDONYMIZED:
        return [
            (child_label, True)
            if message.direction.value == "outbound"
            else (_stable_participant_identity(message), False)
            for message in messages
        ]
    participant_ids = sorted(
        {
            message.sender_id
            for message in messages
            if message.direction.value == "inbound" and message.sender_id
        }
    )
    alias_by_sender = {
        sender_id: ("other" if index == 0 else f"other_{index + 1}")
        for index, sender_id in enumerate(participant_ids)
    }
    name_by_sender: dict[str, str] = {}
    for message in messages:
        raw_name = (message.sender_name or "").strip()
        sender_id = message.sender_id
        if (
            message.direction.value == "inbound"
            and sender_id
            and sender_id not in name_by_sender
            and raw_name
        ):
            name_by_sender[sender_id] = raw_name
    label_by_sender: dict[str, str] = {}
    used_labels: set[str] = set()
    for message in messages:
        sender_id = message.sender_id
        if message.direction.value == "outbound" or not sender_id:
            continue
        if sender_id in label_by_sender:
            continue
        base = name_by_sender.get(sender_id) or alias_by_sender[sender_id]
        label = base
        suffix = 2
        while label in used_labels:
            label = f"{base} ({suffix})"
            suffix += 1
        used_labels.add(label)
        label_by_sender[sender_id] = label
    unknown_index = 0
    resolved: list[tuple[str, bool]] = []
    for message in messages:
        if message.direction.value == "outbound":
            resolved.append((child_label, True))
        elif message.sender_id:
            resolved.append((label_by_sender[message.sender_id], False))
        else:
            unknown_index += 1
            base = f"unknown_participant_{unknown_index}"
            label = base
            suffix = 2
            while label in used_labels:
                label = f"{base} ({suffix})"
                suffix += 1
            used_labels.add(label)
            resolved.append((label, False))
    return resolved


class GuardConversationBuilder:
    def __init__(
        self,
        message_repo: MessageRepository,
        *,
        max_messages: int = 100,
        identity_mode: str = IDENTITY_MODE_LEGACY,
    ) -> None:
        self._messages = message_repo
        self._max_messages = max_messages
        self._identity_mode = validate_identity_mode(identity_mode)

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
            elif self._identity_mode == IDENTITY_MODE_STABLE_PSEUDONYMIZED:
                # Incoming identities are authoritative and validated
                # against the P contract: no alias generation, no
                # order-based renumbering, no raw-identifier fallback.
                role = _stable_participant_identity(message)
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
    messages of the same day. ``identity_mode`` selects the sender-label
    contract (see :func:`resolve_sender_labels`); the default ``legacy``
    keeps the historical labels byte-identically.
    """

    def __init__(
        self,
        message_repo: MessageRepository,
        *,
        max_messages: int = 50,
        max_new_messages: int = 40,
        enrichment_service: MediaEnrichmentService | None = None,
        newsletter_channel_chat_type: bool = False,
        identity_mode: str = IDENTITY_MODE_LEGACY,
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
        self._identity_mode = validate_identity_mode(identity_mode)
        # Newsletter routing: the newsletter processor's builder labels
        # ``@newsletter`` chats ``"channel"``; every other builder (Security
        # and every default construction) keeps the historical
        # ``"private"`` label, so analyzer inputs are byte-identical to
        # the pre-newsletter behavior whenever the feature is off.
        self._newsletter_channel_chat_type = newsletter_channel_chat_type

    def _chat_type_for(self, chat_id: str) -> str:
        if chat_id.endswith("@g.us"):
            return "group"
        if chat_id.endswith("@newsletter") and self._newsletter_channel_chat_type:
            return "channel"
        return "private"

    async def build(
        self,
        *,
        child_user_id: str,
        child_name: str,
        connection_id: str,
        chat_id: str,
        timezone_name: str,
        as_of: datetime,
        chat_name: str | None = None,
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
                chat_type=self._chat_type_for(chat_id),
                connection_id=connection_id,
                timezone=zone.key,
                window_start=observed_at,
                window_end=observed_at,
                monitored_child_role="child",
                chat_name=self._display_name(chat_name, (), chat_id),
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
        window_ids = {message.id for message in messages}
        if any(message.id not in window_ids for message in batch):
            # Out-of-order straggler: the capped window (the last
            # max_messages of the day ending at the batch boundary) cannot
            # contain the oldest pending message once ≥ max_messages newer
            # same-day messages exist. Missing batch members are always a
            # chronological prefix, so re-anchor the batch at the straggler
            # itself — as the boundary's maximum tuple it is always inside
            # the reloaded capped window. The dropped pendings anchor the
            # next batch, so every pending message is eventually processed.
            _logger.warning(
                "guard conversation re-anchored at out-of-order straggler "
                "child_user_id=%s chat_id=%s batch=%d reduced_to=%d window_count=%d",
                child_user_id,
                chat_id,
                len(batch),
                1,
                len(messages),
            )
            batch = batch[:1]
            boundary = batch[0]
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

        # The newsletter exemption: @newsletter chats are published
        # channel content that never entered the pseudonymization
        # pipeline (original channel ids and senders), so their labels
        # always resolve through the LEGACY derivation — the stable-mode
        # P identifier contract never applies to channel posts.
        sender_labels = resolve_sender_labels(
            messages,
            child_name,
            identity_mode=(
                IDENTITY_MODE_LEGACY
                if chat_id.endswith("@newsletter")
                else self._identity_mode
            ),
        )
        simple_messages: list[SimpleConversationMessage] = []
        for message, (sender, is_monitored_child) in zip(
            messages, sender_labels, strict=True
        ):
            if message.direction.value == "inbound" and not message.sender_id:
                identity_reasons.append("inbound sender attribution is missing")
            enriched_message = enriched_by_id.get(message.id)
            simple_messages.append(
                SimpleConversationMessage(
                    id=message.id,
                    sender=sender,
                    is_monitored_child=is_monitored_child,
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
                    edited_at=message.edited_at,
                )
            )

        return SimpleConversation(
            child_user_id=child_user_id,
            child_name=child_name,
            chat_id=chat_id,
            chat_type=self._chat_type_for(chat_id),
            connection_id=connection_id,
            timezone=zone.key,
            window_start=window_start,
            window_end=window_end,
            monitored_child_role="child",
            chat_name=self._display_name(chat_name, messages, chat_id),
            messages=tuple(simple_messages),
            truncated=window.truncated,
            omitted_message_count=window.omitted_message_count,
            identity_verified=not identity_reasons,
            identity_reason="; ".join(dict.fromkeys(identity_reasons)) or None,
            pending_message_ids=tuple(message.id for message in batch),
        )

    @staticmethod
    def _display_name(
        provided_name: str | None,
        messages: Sequence[Message],
        chat_id: str,
    ) -> str:
        """Resolve the display name for the conversation.

        The chat-state name (kept fresh by the WAHA chat-metadata sync /
        provider-supplied names at ingestion) takes precedence over
        historical message-level names, so a rename is reflected on the
        next analysis even when the window still holds messages carrying
        the old name. Message names remain the fallback (providers that
        only name chats on messages), then the raw chat id. Never
        ``None`` — the incident/alert surfaces render this directly.
        """
        if provided_name:
            return provided_name
        for message in reversed(messages):
            if message.chat_name:
                return message.chat_name
        return chat_id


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
