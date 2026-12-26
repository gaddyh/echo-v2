"""Parse GOWS message envelopes from the WAHA event inbox.

The batch agent stores the raw GOWS (Whatsmeow-based) serialization:
top-level Go-style keys (``Info``, ``Message``, ``IsReal``…) with the
inner ``Message`` in protobuf-JSON style (``conversation``,
``audioMessage``…). This module is the adapter boundary: GOWS JSON never
escapes it — everything downstream sees the provider-neutral
:class:`ProviderMessageEvent` contract, exactly like the Green and Baileys
adapters.

AI-assistant (``@bot`` namespace) conversations parse like any private
chat: bot replies arrive as ``richResponseMessage`` protocol messages
whose text submessages are joined into the message body. The
``MESSAGE_EDIT`` protocol events a bot emits while streaming/
regenerating a reply parse as EDIT events (target message id + the
edited content — replace semantics): the consumer applies them to the
earlier message instead of persisting new rows, so the reply keeps its
complete final text without duplicate conversational messages.

Edit outcome classification: an edit that can never be applied to its
target (an unresolvable target identifier, end-to-end-encrypted
replacement content — ``secretEncryptedMessage`` wrapping, an
unsupported content format, a malformed payload) is suppressed with an
explicit machine-readable ``edit_*`` outcome code the consumer
completes distinctly with diagnostics. A verified empty-content edit
(a removed caption, a cleared text) extracts as ``""`` and is APPLIED,
never classified contentless; content is never silently discarded
based on extraction failure alone.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from echo_v2.domain.waha import WahaInboxMessage, WahaMediaPayload
from echo_v2.ports.whatsapp import (
    ConnectionRef,
    MessageDirection,
    MessageKind,
    MessageSource,
    ProviderMessageEvent,
)

__all__ = [
    "EDIT_OUTCOME_CODES",
    "WahaEnvelopeFields",
    "extract_media",
    "parse_envelope",
    "parse_envelope_fields",
]

_logger = logging.getLogger("echo_v2.services.waha_messages")

_PROVIDER = "waha"

# Message key → (provider-neutral kind, WAHA media type for HKDF info).
_MEDIA_KEYS: dict[str, tuple[MessageKind, str]] = {
    "audioMessage": (MessageKind.AUDIO, "audio"),
    "imageMessage": (MessageKind.IMAGE, "image"),
    "videoMessage": (MessageKind.VIDEO, "video"),
    "documentMessage": (MessageKind.DOCUMENT, "document"),
    "stickerMessage": (MessageKind.OTHER, "sticker"),
}


def _required_dict(payload: dict[str, Any], field: str) -> dict[str, Any]:
    value = payload.get(field)
    if not isinstance(value, dict):
        raise TypeError(f"GOWS envelope is missing {field}")
    return value


def _message_content(payload: dict[str, Any]) -> dict[str, Any] | None:
    message = payload.get("Message")
    if message is None:
        return None
    if not isinstance(message, dict):
        raise TypeError("GOWS envelope has invalid Message")
    return message


def _text_of(message: dict[str, Any] | None) -> str | None:
    """Extract the body text: plain/extended text, else a media caption."""
    if message is None:
        return None
    conversation = message.get("conversation")
    if isinstance(conversation, str) and conversation:
        return conversation
    extended = message.get("extendedTextMessage")
    if isinstance(extended, dict) and isinstance(extended.get("text"), str):
        return str(extended["text"])
    rich = _rich_response_text(message)
    if rich is not None:
        return rich
    for key in ("imageMessage", "videoMessage", "documentMessage"):
        media = message.get(key)
        if isinstance(media, dict) and isinstance(media.get("caption"), str):
            caption: str = media["caption"]
            return caption or None
    return None


def _rich_response_text(message: dict[str, Any]) -> str | None:
    """Extract an AI-assistant (``richResponseMessage``) reply body.

    Meta AI and other WhatsApp bots answer through the
    ``richResponseMessage`` protocol message: an ordered list of
    content submessages, each text block carrying its ``messageText``
    (whatsmeow proto ``AIRichResponseSubMessage.messageText`` — the
    only text-bearing field; ``unifiedResponse`` is opaque bytes).
    Text blocks are joined with newlines in their protocol order.
    """
    rich = message.get("richResponseMessage")
    if not isinstance(rich, dict):
        return None
    submessages = rich.get("submessages")
    if not isinstance(submessages, list):
        return None
    parts = [
        sub["messageText"]
        for sub in submessages
        if isinstance(sub, dict)
        and isinstance(sub.get("messageText"), str)
        and sub["messageText"]
    ]
    return "\n".join(parts) if parts else None


#: ``ProtocolMessage.Type.MESSAGE_EDIT`` (whatsmeow/Baileys wire
#: proto, field 2): the protocol event WhatsApp bots emit while
#: streaming/regenerating a reply — it edits an EARLIER message
#: (``protocolMessage.key`` / ``EditTargetID``), so persisting it as a
#: conversational message would duplicate the reply (GOWS marks the
#: rows ``is_real=0``; verified live on waha-01, 2026-12-26: 25 edit
#: events around 6 ``richResponseMessage`` replies of one Meta AI
#: conversation). Proto JSON renders the enum as its name string; the
#: numeric form (14, pinned by the wire proto itself) is accepted too.
_PROTOCOL_MESSAGE_EDIT = "MESSAGE_EDIT"
_PROTOCOL_MESSAGE_EDIT_VALUE = 14

#: ``SecretEncryptedMessage.SecretEncType.MESSAGE_EDIT`` (whatsmeow
#: wire proto): the encrypted-edit variant. GOWS renders the enum as
#: its name string; the numeric form (2, pinned by the wire proto) is
#: accepted too.
_SECRET_ENC_MESSAGE_EDIT_VALUE = 2

#: Machine-readable outcome codes for edit-shaped envelopes that can
#: never be applied to their target. Carried through ``suppress_reason``
#: (the stable-mode sanitizer propagates the marker verbatim), so the
#: consumer completes each claim with an explicit, distinguishable
#: outcome and a diagnostic pipeline event instead of counting the row
#: as contentless protocol traffic. Production evidence (read-only,
#: 2026-12-26): 536 all-time contentless ``other`` message rows carry a
#: ``secretEncryptedMessage`` envelope — 156 of the 2026-12-20..27
#: window are edits (137 ``secretEncType="MESSAGE_EDIT"``, 19 more with
#: ``Info.Edit="1"`` + ``MsgBotInfo.EditTargetID``), all with a
#: resolvable target and end-to-end-ENCRYPTED content: UNRESOLVED
#: EVIDENCE (whether the provider can ever supply the decrypted
#: replacement content is under investigation in the WAHA/GOWS lab) —
#: never successfully processed messages.
_EDIT_OUTCOME_MISSING_TARGET = "edit_missing_target"
_EDIT_OUTCOME_ENCRYPTED = "edit_encrypted"
_EDIT_OUTCOME_UNSUPPORTED = "edit_unsupported"
_EDIT_OUTCOME_UNRESOLVED = "edit_unresolved"
_EDIT_OUTCOME_MALFORMED = "edit_malformed"

#: All edit outcome codes (the ``suppress_reason`` prefix contract the
#: consumer branches on — never route these rows, but never count them
#: as history-sync or contentless traffic either).
EDIT_OUTCOME_CODES = (
    _EDIT_OUTCOME_MISSING_TARGET,
    _EDIT_OUTCOME_ENCRYPTED,
    _EDIT_OUTCOME_UNSUPPORTED,
    _EDIT_OUTCOME_UNRESOLVED,
    _EDIT_OUTCOME_MALFORMED,
)


def _is_protocol_edit(message: dict[str, Any] | None) -> bool:
    """Whether the envelope is a MESSAGE_EDIT protocol event."""
    if message is None:
        return False
    protocol = message.get("protocolMessage")
    if not isinstance(protocol, dict):
        return False
    return protocol.get("type") in (
        _PROTOCOL_MESSAGE_EDIT,
        _PROTOCOL_MESSAGE_EDIT_VALUE,
    )


def _effective_protocol_edit(message: dict[str, Any]) -> dict[str, Any] | None:
    """The authoritative MESSAGE_EDIT protocol dict of an envelope.

    GOWS re-wraps engine-decrypted edits in a synthetic outer
    protocolMessage (verified live 2026-12-26,
    ``exp/ENCRYPTED_EDIT_INVESTIGATION.md``): the outer envelope's
    ``editedMessage`` carries the SENDER'S original edit envelope — a
    nested ``protocolMessage`` with its own ``key``/``timestampMS`` and
    the replacement content in ITS ``editedMessage``. The inner
    envelope is authoritative (the outer is transport wrapping, without
    a timestamp). Plain (non-wrapped) MESSAGE_EDIT envelopes — bot
    streaming rows and plaintext-format edits — return their own
    protocol dict unchanged.
    """
    protocol = message.get("protocolMessage")
    if not isinstance(protocol, dict):
        return None
    edited = protocol.get("editedMessage")
    if isinstance(edited, dict):
        inner = edited.get("protocolMessage")
        if isinstance(inner, dict) and inner.get("type") in (
            _PROTOCOL_MESSAGE_EDIT,
            _PROTOCOL_MESSAGE_EDIT_VALUE,
        ):
            return inner
    return protocol


def _protocol_edit_target(info: dict[str, Any], message: dict[str, Any]) -> str | None:
    """The WhatsApp message id a MESSAGE_EDIT event replaces.

    ``protocolMessage.key.ID`` (GOWS serializes the field capitalized;
    the lowercase ``id`` form — Baileys-normalized payloads — is
    accepted too) is the authoritative protocol location;
    ``Info.MsgBotInfo.EditTargetID`` (the bot-edit metadata every row of
    the waha-01 incident carried) is the fallback. ``None`` when neither
    carries a usable id.
    """
    protocol = _effective_protocol_edit(message)
    if isinstance(protocol, dict):
        key = protocol.get("key")
        if isinstance(key, dict):
            key_id = key.get("ID")
            if not (isinstance(key_id, str) and key_id):
                key_id = key.get("id")
            if isinstance(key_id, str) and key_id:
                return key_id
    bot_info = info.get("MsgBotInfo")
    if isinstance(bot_info, dict):
        target = bot_info.get("EditTargetID")
        if isinstance(target, str) and target:
            return target
    return None


def _edited_message(message: dict[str, Any]) -> dict[str, Any] | None:
    """The replacement content a MESSAGE_EDIT carries (replace
    semantics — the full new message, not a diff)."""
    protocol = _effective_protocol_edit(message)
    if not isinstance(protocol, dict):
        return None
    edited: dict[str, Any] | None = protocol.get("editedMessage")
    return edited if isinstance(edited, dict) else None


def _protocol_edit_timestamp_ms(message: dict[str, Any]) -> int | None:
    """The raw WhatsApp edit timestamp of a MESSAGE_EDIT
    (``protocolMessage.timestampMS`` — GOWS serializes the field with
    capitalized MS; the lowercase ``timestampMs`` form is accepted too —
    epoch milliseconds as digit strings, coerced exactly like
    ``fileLength``); ``None`` when absent or invalid."""
    protocol = _effective_protocol_edit(message)
    if not isinstance(protocol, dict):
        return None
    raw = protocol.get("timestampMS")
    if not (isinstance(raw, str) and raw.isdigit()) and not isinstance(raw, int):
        raw = protocol.get("timestampMs")
    if isinstance(raw, str) and raw.isdigit():
        raw = int(raw)
    return raw if isinstance(raw, int) and raw > 0 else None


def _protocol_edit_timestamp(message: dict[str, Any]) -> datetime | None:
    """The WhatsApp edit timestamp of a MESSAGE_EDIT (``timestampMs``,
    epoch milliseconds — GOWS serializes int64 fields as digit strings,
    coerced exactly like ``fileLength``). The authoritative ordering key
    for edit application; ``None`` when absent (the caller falls back
    to the row's own timestamp)."""
    raw = _protocol_edit_timestamp_ms(message)
    if raw is None:
        return None
    try:
        return datetime.fromtimestamp(raw / 1000, tz=timezone.utc)
    except (OSError, OverflowError, ValueError):
        return None


def _is_encrypted_edit(info: dict[str, Any], message: dict[str, Any]) -> bool:
    """Whether the envelope is an edit whose replacement content is
    end-to-end ENCRYPTED (``Message.secretEncryptedMessage``).

    WhatsApp delivers some edits (verified on production rows:
    ``secretEncType="MESSAGE_EDIT"``; the marker-less form carries
    ``Info.Edit="1"`` plus ``Info.MsgBotInfo.EditTargetID``) inside a
    ``secretEncryptedMessage`` wrapper Echo cannot decrypt — a
    permanently unsupported format, never applicable and never proof
    of a contentless event. Other secret-encrypted protocol traffic
    (e.g. ``POLL_ADD_OPTION``, which carries ``Info.Edit=""``) is not
    an edit and keeps its existing handling. Proto JSON renders the
    enum as its name string; the numeric form (2, pinned by the wire
    proto: UNKNOWN=0, EVENT_EDIT=1, MESSAGE_EDIT=2, MESSAGE_SCHEDULE=3,
    POLL_EDIT=4, POLL_ADD_OPTION=5) is accepted too.
    """
    secret = message.get("secretEncryptedMessage")
    if not isinstance(secret, dict):
        return False
    enc_type = secret.get("secretEncType")
    if enc_type in (_PROTOCOL_MESSAGE_EDIT, _SECRET_ENC_MESSAGE_EDIT_VALUE):
        return True
    if enc_type is not None:
        return False
    edit = info.get("Edit")
    if not isinstance(edit, str) or not edit:
        return False
    bot_info = info.get("MsgBotInfo")
    return (
        isinstance(bot_info, dict)
        and isinstance(bot_info.get("EditTargetID"), str)
        and bool(bot_info.get("EditTargetID"))
    )


#: The text-bearing fields of an edit's replacement message (replace
#: semantics): an EXPLICIT string value on one of these fields — even
#: the empty string — is the strongest proof the payload can give of
#: the edit's text content (an intentional removal when empty).
_EDIT_TEXT_KEYS = ("conversation", "extendedTextMessage", "richResponseMessage")

#: The caption-bearing media fields of an edit's replacement message.
_EDIT_MEDIA_KEYS = ("imageMessage", "videoMessage", "documentMessage")


def _digit_ms(raw: Any) -> int | None:
    """Coerce a GOWS int64-as-digit-string epoch-milliseconds value."""
    if isinstance(raw, str) and raw.isdigit():
        raw = int(raw)
    return raw if isinstance(raw, int) and raw > 0 else None


def _encrypted_edit_recovery(
    info: dict[str, Any], message: dict[str, Any]
) -> dict[str, Any] | None:
    """Privacy-safe recovery fields for an end-to-end-encrypted edit.

    Retains exactly what a future authorized re-processing (a
    decryption capability — whatsmeow implements it given the receiving
    session's stored per-message secret) needs: the opaque target
    message id, the edit's protocol timestamp and the CIPHERTEXT
    envelope (``secretEncType``/``encPayload``/``encIV`` — encrypted by
    construction, never readable content). No JIDs, no content, no
    names; ``None`` when the payload carries nothing usable.
    """
    secret = message.get("secretEncryptedMessage")
    if not isinstance(secret, dict):
        return None
    recovery: dict[str, Any] = {}
    key = secret.get("targetMessageKey")
    if isinstance(key, dict):
        key_id = key.get("ID")
        if isinstance(key_id, str) and key_id:
            recovery["target"] = key_id
    bot_info = info.get("MsgBotInfo")
    if not isinstance(bot_info, dict):
        bot_info = {}
    if "target" not in recovery:
        target = bot_info.get("EditTargetID")
        if isinstance(target, str) and target:
            recovery["target"] = target
    timestamp_ms = _digit_ms(bot_info.get("EditSenderTimestampMS"))
    if timestamp_ms is not None:
        recovery["edited_at_ms"] = timestamp_ms
    enc_type = secret.get("secretEncType")
    if enc_type is not None:
        recovery["secret_enc_type"] = enc_type
    enc_payload = secret.get("encPayload")
    if isinstance(enc_payload, str) and enc_payload:
        recovery["enc_payload"] = enc_payload
    enc_iv = secret.get("encIV")
    if isinstance(enc_iv, str) and enc_iv:
        recovery["enc_iv"] = enc_iv
    return recovery or None


def _protocol_edit_recovery(
    info: dict[str, Any], message: dict[str, Any], target: str
) -> dict[str, Any]:
    """Privacy-safe recovery fields for a protocol edit that can never
    be applied (unresolved/unsupported/malformed content).

    Only the opaque target message id and the edit's protocol
    timestamp — the replacement CONTENT is deliberately not retained
    (its shape is unvalidated/unknown, so retaining it verbatim would
    violate the privacy contract). This identifies WHICH message had an
    unresolved edit; recovering its content would require a future
    privacy-reviewed envelope-retention decision, documented as a
    known limitation.
    """
    recovery: dict[str, Any] = {"target": target}
    timestamp_ms = _protocol_edit_timestamp_ms(message)
    if timestamp_ms is not None:
        recovery["edited_at_ms"] = timestamp_ms
    return recovery


def _edit_content(
    edited: dict[str, Any] | None,
) -> tuple[str | None, str | None]:
    """Classify the replacement content a MESSAGE_EDIT carries.

    Returns ``(outcome, text)``: a ``None`` outcome with the extracted
    ``text`` — possibly ``""`` ONLY when a text-bearing field carries
    an explicit empty string value (a VERIFIED intentional removal,
    applied to the target as the new empty text) — for extractable
    content; or an outcome code with ``None`` text, which the caller
    surfaces as an explicit diagnostic outcome instead of classifying
    the edit contentless or stale:

    - ``edit_malformed`` — the payload is structurally invalid (the
      replacement missing, not an object, or a recognized field with a
      non-string value).
    - ``edit_unresolved`` — no text-bearing field carries ANY value: an
      ABSENT caption or an empty replacement object is NOT proof of an
      intentional removal (protobuf default omission and trimmed
      payloads are indistinguishable from removal), so the content is
      unresolved evidence — never applied as empty.
    - ``edit_unsupported`` — the replacement carries only recognized
      non-text formats (sticker, audio, poll, …) or unrecognized keys:
      content exists in a shape no text can be extracted from.
    """
    if not isinstance(edited, dict):
        return _EDIT_OUTCOME_MALFORMED, None
    conversation = edited.get("conversation")
    if conversation is not None:
        return (
            (None, conversation)
            if isinstance(conversation, str)
            else (_EDIT_OUTCOME_MALFORMED, None)
        )
    extended = edited.get("extendedTextMessage")
    if extended is not None:
        if not isinstance(extended, dict):
            return _EDIT_OUTCOME_MALFORMED, None
        text = extended.get("text")
        if text is not None:
            return (
                (None, text)
                if isinstance(text, str)
                else (_EDIT_OUTCOME_MALFORMED, None)
            )
    rich = edited.get("richResponseMessage")
    if rich is not None:
        if not isinstance(rich, dict):
            return _EDIT_OUTCOME_MALFORMED, None
        submessages = rich.get("submessages")
        if isinstance(submessages, list):
            explicit = [
                sub
                for sub in submessages
                if isinstance(sub, dict) and "messageText" in sub
            ]
            if explicit:
                if any(not isinstance(sub["messageText"], str) for sub in explicit):
                    return _EDIT_OUTCOME_MALFORMED, None
                return None, "\n".join(sub["messageText"] for sub in explicit)
    for key in _EDIT_MEDIA_KEYS:
        media = edited.get(key)
        if media is not None:
            if not isinstance(media, dict):
                return _EDIT_OUTCOME_MALFORMED, None
            caption = media.get("caption")
            if caption is not None:
                return (
                    (None, caption)
                    if isinstance(caption, str)
                    else (_EDIT_OUTCOME_MALFORMED, None)
                )
            # An ABSENT caption is not proof it was removed.
            return _EDIT_OUTCOME_UNRESOLVED, None
    if not edited or any(key in _EDIT_TEXT_KEYS for key in edited):
        # No replacement fields at all, or a text-bearing container
        # whose text field is absent (e.g. an empty ``editedMessage``
        # object): absence is not proof of intentional removal.
        return _EDIT_OUTCOME_UNRESOLVED, None
    return _EDIT_OUTCOME_UNSUPPORTED, None


def _kind_of(message: dict[str, Any] | None) -> MessageKind:
    if message is None:
        return MessageKind.OTHER
    if (
        "conversation" in message
        or "extendedTextMessage" in message
        or "richResponseMessage" in message
    ):
        return MessageKind.TEXT
    for key, (kind, _media_type) in _MEDIA_KEYS.items():
        if key in message:
            return kind
    if "reactionMessage" in message:
        return MessageKind.REACTION
    return MessageKind.OTHER


def _bool_field(info: dict[str, Any], field: str) -> bool | None:
    value = info.get(field)
    if isinstance(value, bool):
        return value
    return None


def _media_payload_from_data(data: str) -> WahaMediaPayload | None:
    try:
        envelope = _parse_json(data)
    except ValueError:
        return None
    content = _message_content(envelope)
    if content is None:
        return None
    for key, (kind, media_type) in _MEDIA_KEYS.items():
        media = content.get(key)
        if not isinstance(media, dict):
            continue
        url = media.get("URL")
        media_key = media.get("mediaKey")
        if not isinstance(url, str) or not url:
            return None
        if not isinstance(media_key, str) or not media_key:
            return None
        file_length_raw = media.get("fileLength")
        file_sha256 = media.get("fileSHA256")
        # GOWS serializes int64 fields as JSON strings ("7023").
        if isinstance(file_length_raw, str) and file_length_raw.isdigit():
            file_length_raw = int(file_length_raw)
        if not isinstance(file_length_raw, int) or not isinstance(file_sha256, str):
            return None
        return WahaMediaPayload(
            media_type=media_type,
            kind=kind.value,
            url=url,
            media_key=media_key,
            file_length=file_length_raw,
            file_sha256=file_sha256,
            mimetype=media.get("mimetype")
            if isinstance(media.get("mimetype"), str)
            else None,
            file_name=media.get("fileName")
            if isinstance(media.get("fileName"), str)
            else None,
        )
    return None


def extract_media(message: WahaInboxMessage) -> WahaMediaPayload | None:
    """Return the media descriptor for a message, if it carries one.

    Only messages with both a CDN ``URL`` and a ``mediaKey`` are considered
    downloadable — anything else is fundamentally unavailable media (the
    enrichment layer marks it terminal instead of retrying).
    """
    return _media_payload_from_data(message.data)


def _parse_json(data: str) -> dict[str, Any]:
    try:
        payload = json.loads(data)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise ValueError("GOWS envelope is not valid JSON") from exc
    if not isinstance(payload, dict):
        raise TypeError("GOWS envelope must be a JSON object")
    return payload


@dataclass(frozen=True)
class WahaEnvelopeFields:
    """The raw GOWS identity/content fields one envelope carries.

    Extracted by :func:`parse_envelope_fields` — the log-free parsing core
    shared by the consumer path (:func:`parse_envelope`, which logs) and
    the stable-pseudonymized ingestion path (which must never log raw
    identifiers). The raw values are transient: the stable path
    pseudonymizes or drops every identifying field before persistence.
    ``suppress_reason`` marks envelopes that must never route into the
    conversation pipeline: the stable-mode sanitized suppression
    marker, and edit-shaped events that can never be applied — an
    unresolvable target identifier, end-to-end-encrypted replacement
    content, an unsupported content format or a malformed payload (the
    ``edit_*`` outcome codes). ``edit_target_id`` marks a MESSAGE_EDIT
    that resolves: the consumer applies ``text`` (the replacement
    content, possibly ``""`` for a verified empty-content edit) to that
    earlier message instead of persisting a new row.
    """

    chat_id: str
    is_from_me: bool
    sender_id: str | None
    push_name: str | None
    is_group: bool | None
    text: str | None
    kind: MessageKind
    media: WahaMediaPayload | None
    is_history_sync: bool
    suppress_reason: str | None = None
    # A MESSAGE_EDIT of any conversational namespace (private, group,
    # bot): the WhatsApp message id of the earlier message this edit
    # replaces. ``text`` carries the edited content (replace semantics
    # — last edit wins, possibly ``""`` for a verified empty-content
    # edit), and the consumer applies it to the target instead of
    # persisting a new message, so a streaming bot reply keeps its
    # complete final text. ``edit_timestamp``
    # (``protocolMessage.timestampMs``) is the ordering key: an edit
    # only overwrites a same-or-newer edit.
    edit_target_id: str | None = None
    edit_timestamp: datetime | None = None
    # Privacy-safe recovery fields for an edit that can never be
    # applied (the ``edit_*`` outcome codes): the opaque target message
    # id, the edit's protocol timestamp and — for encrypted edits — the
    # ciphertext envelope. Never content, never raw identifiers; the
    # stable path persists exactly these under
    # ``EchoStable.edit_recovery`` so a future authorized re-processing
    # has its source (the agent deletes its GOWS-side rows after ACK —
    # Echo's inbox row is the only copy).
    edit_recovery: dict[str, Any] | None = None


def parse_envelope_fields(data: str) -> WahaEnvelopeFields:
    """Extract the identity/content fields from one GOWS envelope.

    Pure and log-free (raw JIDs, push names and text must never be
    logged on the stable ingestion path). Raises ``ValueError``/
    ``TypeError`` on malformed envelopes — the same errors
    :func:`parse_envelope` raises, from the same validation.
    """
    envelope = _parse_json(data)
    info = _required_dict(envelope, "Info")
    content = _message_content(envelope)

    chat_id = info.get("Chat")
    if not isinstance(chat_id, str) or not chat_id:
        raise ValueError("GOWS envelope is missing Info.Chat")

    is_from_me = _bool_field(info, "IsFromMe")
    if is_from_me is None:
        raise ValueError("GOWS envelope is missing Info.IsFromMe")

    sender_id = info.get("Sender")
    if sender_id is not None and not isinstance(sender_id, str):
        raise ValueError("GOWS envelope has invalid Info.Sender")
    push_name = info.get("PushName")
    if push_name is not None and not isinstance(push_name, str):
        raise ValueError("GOWS envelope has invalid Info.PushName")

    # Stable-mode sanitized payloads carry an explicit suppression
    # marker (Echo's own artifact — never a GOWS field): durably
    # received, never routed. A raw envelope never sets it.
    suppress_reason: str | None = None
    echo_stable = envelope.get("EchoStable")
    if isinstance(echo_stable, dict):
        reason = echo_stable.get("suppress")
        if isinstance(reason, str) and reason:
            suppress_reason = reason

    # A MESSAGE_EDIT protocol event carries the edit of an EARLIER
    # message (a participant editing their message, a bot streaming/
    # regenerating its reply): the event resolves to (target message
    # id, edited content, edit timestamp) and the consumer APPLIES it
    # to the target — the persisted message keeps its complete final
    # text, identity, sender attribution and original timestamp, and
    # no duplicate conversational message is created. Supported for
    # every conversational namespace (private, group, bot); newsletter
    # channels are one-way and keep the historical passthrough. An edit
    # that can never be applied is suppressed with an EXPLICIT
    # machine-readable outcome code (missing target identifier,
    # encrypted replacement content, unsupported content format,
    # malformed payload) — never silently discarded and never counted
    # as contentless protocol traffic (the consumer records a distinct
    # diagnostic outcome for each).
    edit_target_id: str | None = None
    edit_timestamp: datetime | None = None
    edit_recovery: dict[str, Any] | None = None
    text = _text_of(content)
    if (
        content is not None
        and not chat_id.endswith("@newsletter")
        and suppress_reason is None
    ):
        if _is_protocol_edit(content):
            target = _protocol_edit_target(info, content)
            if target is None:
                suppress_reason = _EDIT_OUTCOME_MISSING_TARGET
            else:
                outcome, edited_text = _edit_content(_edited_message(content))
                if outcome is not None:
                    suppress_reason = outcome
                    # Privacy-safe recovery fields: WHICH message had the
                    # edit and when (never the unvalidated content).
                    edit_recovery = _protocol_edit_recovery(info, content, target)
                else:
                    assert edited_text is not None
                    edit_target_id = target
                    edit_timestamp = _protocol_edit_timestamp(content)
                    text = edited_text
        elif _is_encrypted_edit(info, content):
            suppress_reason = _EDIT_OUTCOME_ENCRYPTED
            # The ciphertext envelope is privacy-safe by construction —
            # retaining it keeps a future decryption capability possible.
            edit_recovery = _encrypted_edit_recovery(info, content)

    return WahaEnvelopeFields(
        chat_id=chat_id,
        is_from_me=is_from_me,
        sender_id=sender_id,
        push_name=push_name,
        is_group=_bool_field(info, "IsGroup"),
        text=text,
        kind=_kind_of(content),
        media=_media_payload_from_data(data),
        # ``SourceWebMsg`` is the WebMessageInfo whatsmeow reconstructs
        # synced history from; it is null on live deliveries (verified
        # against the 2026-11-27 pairing flush). Missing or malformed
        # values default to live — never suppress on ambiguity.
        is_history_sync=bool(envelope.get("SourceWebMsg")),
        suppress_reason=suppress_reason,
        edit_target_id=edit_target_id,
        edit_timestamp=edit_timestamp,
        edit_recovery=edit_recovery,
    )


def parse_envelope(message: WahaInboxMessage) -> ProviderMessageEvent:
    """Normalize one inbox row into the provider-neutral message contract."""
    fields = parse_envelope_fields(message.data)
    media = fields.media
    media_reference = (
        f"{_PROVIDER}:{message.session}:{message.message_id}"
        if media is not None
        else None
    )

    direction = (
        MessageDirection.OUTBOUND if fields.is_from_me else MessageDirection.INBOUND
    )
    _logger.info(
        "waha envelope parsed session=%s message_id=%s chat_id=%s kind=%s "
        "direction=%s is_group=%s has_media=%s",
        message.session,
        message.message_id,
        fields.chat_id,
        fields.kind.value,
        direction.value,
        fields.is_group,
        media is not None,
    )
    return ProviderMessageEvent(
        event_id=f"{_PROVIDER}:{message.session}:{message.message_id}",
        connection=ConnectionRef(
            provider=_PROVIDER, provider_connection_id=message.session
        ),
        chat_id=fields.chat_id,
        provider_message_id=message.message_id,
        direction=direction,
        source=MessageSource.USER if fields.is_from_me else None,
        timestamp=message.whatsapp_timestamp,
        kind=fields.kind,
        text=fields.text,
        sender_id=fields.sender_id,
        sender_name=fields.push_name,
        chat_name=None,
        is_group=fields.is_group,
        media_reference=media_reference,
        edit_target_id=fields.edit_target_id,
        # The protocol timestamp is the ordering key; the row's own
        # WhatsApp timestamp (the edit event's reception time) is the
        # fallback when the protocol omits ``timestampMs``.
        edit_timestamp=fields.edit_timestamp or message.whatsapp_timestamp,
        media_download_url=None,
        is_history_sync=fields.is_history_sync,
        media_mime_type=media.mimetype if media else None,
        media_file_name=media.file_name if media else None,
        media_size=media.file_length if media else None,
        suppress_reason=fields.suppress_reason,
    )
