"""Parse GOWS message envelopes from the WAHA event inbox.

The batch agent stores the raw GOWS (Whatsmeow-based) serialization:
top-level Go-style keys (``Info``, ``Message``, ``IsReal``…) with the
inner ``Message`` in protobuf-JSON style (``conversation``,
``audioMessage``…). This module is the adapter boundary: GOWS JSON never
escapes it — everything downstream sees the provider-neutral
:class:`ProviderMessageEvent` contract, exactly like the Green and Baileys
adapters.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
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
    for key in ("imageMessage", "videoMessage", "documentMessage"):
        media = message.get(key)
        if isinstance(media, dict) and isinstance(media.get("caption"), str):
            caption: str = media["caption"]
            return caption or None
    return None


def _kind_of(message: dict[str, Any] | None) -> MessageKind:
    if message is None:
        return MessageKind.OTHER
    if "conversation" in message or "extendedTextMessage" in message:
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

    return WahaEnvelopeFields(
        chat_id=chat_id,
        is_from_me=is_from_me,
        sender_id=sender_id,
        push_name=push_name,
        is_group=_bool_field(info, "IsGroup"),
        text=_text_of(content),
        kind=_kind_of(content),
        media=_media_payload_from_data(data),
        # ``SourceWebMsg`` is the WebMessageInfo whatsmeow reconstructs
        # synced history from; it is null on live deliveries (verified
        # against the 2026-11-27 pairing flush). Missing or malformed
        # values default to live — never suppress on ambiguity.
        is_history_sync=bool(envelope.get("SourceWebMsg")),
        suppress_reason=suppress_reason,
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
        media_download_url=None,
        is_history_sync=fields.is_history_sync,
        media_mime_type=media.mimetype if media else None,
        media_file_name=media.file_name if media else None,
        media_size=media.file_length if media else None,
        suppress_reason=fields.suppress_reason,
    )
