"""Builder V2 — Universal Analyzer model-input construction (frozen contract).

Derives the Previous/Latest sectioned model input from the durable Baseline B
conversation window produced by :class:`SimpleGuardConversationBuilder`,
without changing any selection, day-scoping, straggler-re-anchoring or
enrichment semantics:

- ``latest_messages`` — the selected pending batch (the messages the
  checkpoint will mark processed), in deterministic chronological order.
- ``previous_messages`` — the chronologically immediately-preceding
  messages of the same local calendar day before the first batch message,
  capped per channel (5 private / 10 group). Previously processed messages
  interleaved inside the batch's chronological span are part of neither
  section and are not serialized — they are not "immediately preceding the
  batch" under the frozen contract.
- Short message IDs ``M1..Mn`` over the combined chronological order —
  request-local, deterministic and reversible to the persistent UUIDs.
- Senders: the monitored child is the explicit ``monitored_child`` marker
  rendered as ``"{child name} (monitored child)"`` (never inferred from
  names — direction-derived), other participants get stable pseudonymous
  ``P1..Pn`` ids in chronological first-appearance order. The frozen
  contract does not serialize other participants' display names. In
  ``GUARD_IDENTITY_MODE=stable_pseudonymized`` the request-local P
  renumbering is disabled — each non-child sender is the conversation
  label verbatim, so upstream pseudonyms (``P7``-style) keep their
  identity across windows and batches.
- ``is_saved_contact`` is serialized as explicit ``null`` for private
  chats: Echo has no saved-contact source and no WAHA call is introduced.
  ``null`` is one of the evaluated context axes (unknown/unavailable).
- ``chat_counterpart`` is serialized as ``"ai_assistant"`` for ``@bot``
  chats ONLY (WhatsApp's AI-assistant namespace — the counterpart is a
  bot, never an unknown human adult); the key is absent for every other
  chat, so all existing serialized inputs stay byte-identical.

The serialized bytes mirror the evaluated ``guardmyteen_ai`` contract:
``json.dumps(payload, ensure_ascii=False)`` with default separators, the
``monitored_child`` sender rendered with the configured name, and
``is_saved_contact`` dropped for non-private channels.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo

from echo_v2.domain.guard_simple import SimpleConversation
from echo_v2.persistence.guard_simple_repositories import (
    GuardProcessingIntegrityError,
)
from echo_v2.services.guard_conversation import (
    IDENTITY_MODE_LEGACY,
    IDENTITY_MODE_STABLE_PSEUDONYMIZED,
    PARTICIPANT_ID_PATTERN,
    validate_identity_mode,
)

__all__ = [
    "MAX_UNIVERSAL_TEXT_LENGTH",
    "UNIVERSAL_CONTEXT_LIMITS",
    "UniversalInput",
    "build_universal_input",
]

_logger = logging.getLogger("echo_v2.services.guard_universal_payload")

# Frozen GuardMyTeen contract limits (previous-message context per channel).
UNIVERSAL_CONTEXT_LIMITS = {"private": 5, "group": 10}
# Frozen Message.text contract cap; longer enriched text is truncated.
MAX_UNIVERSAL_TEXT_LENGTH = 20000


@dataclass(frozen=True)
class UniversalInput:
    """The exact Universal model input plus the request-local id maps."""

    serialized: str
    child_user_id: str
    chat_id: str
    chat_type: str
    previous_message_ids: tuple[str, ...]
    latest_message_ids: tuple[str, ...]
    short_to_id: Mapping[str, str]
    id_to_short: Mapping[str, str]
    local_datetime: str
    previous_context_truncated: bool = False
    text_truncated: bool = False

    @property
    def input_message_ids(self) -> tuple[str, ...]:
        return self.previous_message_ids + self.latest_message_ids

    @property
    def input_short_ids(self) -> frozenset[str]:
        return frozenset(self.short_to_id)

    @property
    def latest_short_ids(self) -> frozenset[str]:
        return frozenset(
            self.id_to_short[message_id]
            for message_id in self.latest_message_ids
            if message_id in self.id_to_short
        )


def _local_parts(timestamp: datetime | None, zone: ZoneInfo) -> tuple[str, str] | None:
    if timestamp is None:
        return None
    local = timestamp.astimezone(zone)
    return local.strftime("%Y-%m-%d"), local.strftime("%H:%M:%S")


def build_universal_input(
    conversation: SimpleConversation,
    *,
    identity_mode: str = IDENTITY_MODE_LEGACY,
) -> UniversalInput:
    """Build the frozen Universal Analyzer input from a built conversation.

    The conversation must carry a non-empty pending batch (the processor's
    gates guarantee a non-blank ``child_name`` and at least one pending
    message before this runs). Raises ``ValueError`` on contract violations
    that indicate a processing-integrity problem — never silently drops a
    selected pending message from the input.

    ``identity_mode='stable_pseudonymized'`` disables the request-local
    ``P1..Pn`` renumbering: each non-child message's sender is the
    conversation label verbatim, so an upstream pseudonym (e.g. ``P7``)
    keeps its identity regardless of which participants appear in the
    current window. The label must satisfy the P identifier contract —
    a missing or invalid identity raises
    ``GuardProcessingIntegrityError`` before any model call (no raw
    phone numbers, JIDs or LIDs in the payload, and no raw value in
    the error). The monitored child keeps the explicit
    ``"{child name} (monitored child)"`` marker, and the short message
    ids ``M1..Mn`` stay request-local and deterministic in both modes
    (evidence ids are unchanged).
    """
    child_name = conversation.child_name.strip()
    if not child_name:
        raise ValueError("Universal input requires the monitored child name")
    validate_identity_mode(identity_mode)
    chat_type = conversation.chat_type
    if chat_type not in UNIVERSAL_CONTEXT_LIMITS:
        raise ValueError(f"Universal input does not support chat type {chat_type!r}")
    pending = set(conversation.pending_message_ids)
    if not pending:
        raise ValueError("Universal input requires a non-empty pending batch")
    latest = [message for message in conversation.messages if message.id in pending]
    missing = pending - {message.id for message in latest}
    if missing:
        raise ValueError(
            "selected pending messages missing from the analyzer input: "
            + ", ".join(sorted(missing))
        )
    first_latest = conversation.messages.index(latest[0])
    preceding = conversation.messages[:first_latest]
    context_limit = UNIVERSAL_CONTEXT_LIMITS[chat_type]
    previous = list(preceding[-context_limit:])
    previous_context_truncated = (
        len(preceding) > len(previous) or conversation.truncated
    )
    combined = previous + latest

    short_to_id: dict[str, str] = {}
    id_to_short: dict[str, str] = {}
    for position, message in enumerate(combined, start=1):
        short_id = f"M{position}"
        short_to_id[short_id] = message.id
        id_to_short[message.id] = short_id

    # Stable pseudonymous participant ids within this request, in
    # chronological first-appearance order over the serialized sections.
    # In stable_pseudonymized mode the incoming identity is authoritative:
    # the conversation label passes through verbatim — no renumbering by
    # window composition or participant order — and must satisfy the P
    # identifier contract, so a raw phone number, JID or LID can never
    # reach the model input (defense in depth behind the validated
    # conversation builder; the pinned cognitive runtime re-validates).
    participant_index = 0
    participant_ids: dict[str, str] = {}
    rendered_messages = []
    text_truncated = False
    zone = ZoneInfo(conversation.timezone)
    for message in combined:
        if message.is_monitored_child:
            sender = "monitored_child"
        elif identity_mode == IDENTITY_MODE_STABLE_PSEUDONYMIZED:
            sender = message.sender
            if not PARTICIPANT_ID_PATTERN.fullmatch(sender):
                raise GuardProcessingIntegrityError(
                    "stable_pseudonymized identity mode requires a valid "
                    f"P-format participant identifier on message {message.id}"
                )
        else:
            if message.sender not in participant_ids:
                participant_index += 1
                participant_ids[message.sender] = f"P{participant_index}"
            sender = participant_ids[message.sender]
        text = message.text
        if len(text) > MAX_UNIVERSAL_TEXT_LENGTH:
            text = text[:MAX_UNIVERSAL_TEXT_LENGTH]
            text_truncated = True
        parts = _local_parts(message.timestamp, zone)
        if parts is None:
            raise ValueError(f"message {message.id} has no timestamp")
        rendered_messages.append(
            {
                "id": id_to_short[message.id],
                "date": parts[0],
                "time": parts[1],
                "sender": sender,
                "text": text,
            }
        )

    boundary_parts = _local_parts(latest[-1].timestamp, zone)
    if boundary_parts is None:
        boundary_parts = _local_parts(conversation.window_end, zone)
    if boundary_parts is None:
        raise ValueError("no batch boundary timestamp available")
    boundary_local = (
        latest[-1].timestamp.astimezone(zone)
        if latest[-1].timestamp is not None
        else conversation.window_end.astimezone(zone)
    )
    local_datetime = boundary_local.strftime("%Y-%m-%dT%H:%M:%S")

    context: dict[str, object] = {
        "chat_type": chat_type,
        "chat_name": (conversation.chat_name or "").strip() or None,
        "monitored_child_name": child_name,
        "local_datetime": local_datetime,
    }
    if chat_type == "private":
        # Echo has no saved-contact source; represent unavailable metadata
        # explicitly rather than inferring anything from it.
        context["is_saved_contact"] = None
    if conversation.chat_id.endswith("@bot"):
        # WhatsApp's AI-assistant namespace (e.g. Meta AI): the structural
        # distinction between an AI assistant and a human contact, so the
        # analyzer never treats the bot as a suspicious unknown adult
        # merely because it is not a saved contact. Present ONLY for
        # @bot chats — every other chat serializes byte-identically to
        # the frozen contract (the pinned cognitive runtime's input
        # validation tolerates additional context keys).
        context["chat_counterpart"] = "ai_assistant"

    payload: dict[str, object] = {
        "context": context,
        "previous_messages": rendered_messages[: len(previous)],
        "latest_messages": rendered_messages[len(previous) :],
    }
    # Exact experiment serialization: the monitored child is rendered with
    # the configured name plus the explicit identity marker.
    data = json.loads(json.dumps(payload, ensure_ascii=False))
    for section in ("previous_messages", "latest_messages"):
        for message in data[section]:
            if message["sender"] == "monitored_child":
                message["sender"] = f"{child_name} (monitored child)"
    serialized = json.dumps(data, ensure_ascii=False)
    _logger.info(
        "universal input built child_user_id=%s chat_id=%s chat_type=%s previous=%d latest=%d truncated_context=%s text_truncated=%s",
        conversation.child_user_id,
        conversation.chat_id,
        chat_type,
        len(previous),
        len(latest),
        previous_context_truncated,
        text_truncated,
    )
    return UniversalInput(
        serialized=serialized,
        child_user_id=conversation.child_user_id,
        chat_id=conversation.chat_id,
        chat_type=chat_type,
        previous_message_ids=tuple(message.id for message in previous),
        latest_message_ids=tuple(message.id for message in latest),
        short_to_id=short_to_id,
        id_to_short=id_to_short,
        local_datetime=local_datetime,
        previous_context_truncated=previous_context_truncated,
        text_truncated=text_truncated,
    )
