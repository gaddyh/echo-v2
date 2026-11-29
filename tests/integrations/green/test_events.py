"""Tests for GreenEventAdapter: Green webhook JSON -> provider events."""

from __future__ import annotations

from datetime import datetime, timezone

from echo_v2.integrations.green.events import GreenEventAdapter
from echo_v2.ports.whatsapp import (
    ConnectionRef,
    ConnectionStatus,
    MessageDirection,
    MessageKind,
    MessageSource,
    ProviderConnectionStateChanged,
    ProviderMessageEvent,
    ProviderMessageStatusEvent,
    WhatsAppEventAdapter,
)


def test_adapter_satisfies_event_adapter_protocol():
    assert isinstance(GreenEventAdapter(), WhatsAppEventAdapter)


def _base(type_webhook: str, **extra) -> dict:
    payload = {
        "typeWebhook": type_webhook,
        "instanceData": {"idInstance": 123},
        "timestamp": 1700000000,
    }
    payload.update(extra)
    return payload


def test_parse_incoming_message():
    payload = _base(
        "incomingMessageReceived",
        chatId="9725@c.us",
        idMessage="m1",
        messageData={"typeMessage": "textMessage", "textMessage": "hi"},
    )
    event = GreenEventAdapter().parse(payload)
    assert isinstance(event, ProviderMessageEvent)
    assert event.connection == ConnectionRef("green", "123")
    assert event.direction is MessageDirection.INBOUND
    assert event.source is None
    assert event.chat_id == "9725@c.us"
    assert event.provider_message_id == "m1"
    assert event.kind is MessageKind.TEXT
    assert event.text == "hi"
    assert event.timestamp == datetime.fromtimestamp(1700000000, timezone.utc)
    assert event.event_id == "incomingMessageReceived:green:123:m1"


def test_parse_outgoing_user_message():
    payload = _base(
        "outgoingMessageReceived",
        chatId="9725@c.us",
        idMessage="m2",
        messageData={
            "typeMessage": "extendedTextMessage",
            "extendedTextMessage": {"text": "reply"},
        },
    )
    event = GreenEventAdapter().parse(payload)
    assert isinstance(event, ProviderMessageEvent)
    assert event.direction is MessageDirection.OUTBOUND
    assert event.source is MessageSource.USER
    assert event.text == "reply"
    assert event.kind is MessageKind.TEXT
    assert event.event_id == "outgoingMessageReceived:green:123:m2"


def test_parse_outgoing_api_message():
    payload = _base(
        "outgoingAPIMessageReceived",
        chatId="9725@c.us",
        idMessage="m3",
        messageData={"typeMessage": "textMessage", "textMessage": "echo sent this"},
    )
    event = GreenEventAdapter().parse(payload)
    assert isinstance(event, ProviderMessageEvent)
    assert event.direction is MessageDirection.OUTBOUND
    assert event.source is MessageSource.API
    assert event.event_id == "outgoingAPIMessageReceived:green:123:m3"


def test_parse_outgoing_status():
    payload = _base(
        "outgoingMessageStatus",
        idMessage="m3",
        messageData={"statusWebhook": "delivered"},
    )
    event = GreenEventAdapter().parse(payload)
    assert isinstance(event, ProviderMessageStatusEvent)
    assert event.provider_message_id == "m3"
    assert event.status == "delivered"
    assert event.connection == ConnectionRef("green", "123")
    assert event.event_id == "outgoingMessageStatus:green:123:m3:delivered"


def test_parse_state_instance_changed_authorized():
    payload = _base(
        "stateInstanceChanged",
        instanceData={"idInstance": 123, "stateInstance": "authorized"},
    )
    event = GreenEventAdapter().parse(payload)
    assert isinstance(event, ProviderConnectionStateChanged)
    assert event.status is ConnectionStatus.CONNECTED
    assert event.provider_raw_status == "authorized"
    assert event.event_id == "stateInstanceChanged:green:123:authorized:1700000000"


def test_parse_state_instance_changed_unknown_state_maps_to_unknown():
    payload = _base(
        "stateInstanceChanged",
        instanceData={"idInstance": 123, "stateInstance": "brandNew"},
    )
    event = GreenEventAdapter().parse(payload)
    assert isinstance(event, ProviderConnectionStateChanged)
    assert event.status is ConnectionStatus.UNKNOWN
    assert event.provider_raw_status == "brandNew"


def test_parse_unknown_type_webhook_returns_none():
    payload = _base("pollMessageReceived")
    assert GreenEventAdapter().parse(payload) is None


def test_parse_non_dict_returns_none():
    assert GreenEventAdapter().parse("not a dict") is None  # type: ignore[arg-type]
    assert GreenEventAdapter().parse(None) is None  # type: ignore[arg-type]


def test_parse_missing_type_webhook_returns_none():
    payload = {"instanceData": {"idInstance": 123}}
    assert GreenEventAdapter().parse(payload) is None


def test_parse_missing_instance_data_returns_none():
    assert GreenEventAdapter().parse({"typeWebhook": "incomingMessageReceived"}) is None


def test_parse_missing_id_instance_returns_none():
    payload = {"typeWebhook": "incomingMessageReceived", "instanceData": {}}
    assert GreenEventAdapter().parse(payload) is None


def test_parse_unknown_type_message_maps_to_other_kind():
    payload = _base(
        "incomingMessageReceived",
        chatId="c",
        idMessage="m",
        messageData={"typeMessage": "stickerMessage"},
    )
    event = GreenEventAdapter().parse(payload)
    assert isinstance(event, ProviderMessageEvent)
    assert event.kind is MessageKind.OTHER


def test_parse_reaction_message_maps_to_reaction_kind():
    payload = _base(
        "incomingMessageReceived",
        chatId="c",
        idMessage="m",
        messageData={"typeMessage": "reactionMessage", "reactionText": "👍"},
    )
    event = GreenEventAdapter().parse(payload)
    assert isinstance(event, ProviderMessageEvent)
    assert event.kind is MessageKind.REACTION


def test_parse_image_message_with_caption():
    payload = _base(
        "incomingMessageReceived",
        chatId="c",
        idMessage="m",
        messageData={"typeMessage": "imageMessage", "caption": "look at this"},
    )
    event = GreenEventAdapter().parse(payload)
    assert isinstance(event, ProviderMessageEvent)
    assert event.kind is MessageKind.IMAGE
    assert event.text == "look at this"


def test_parse_image_message_populates_media_fields():
    payload = _base(
        "incomingMessageReceived",
        chatId="9725@c.us",
        idMessage="m-image",
        messageData={
            "typeMessage": "imageMessage",
            "caption": "look at this",
            "fileMessageData": {
                "downloadUrl": "https://api.green-api.com/waInstance123/file/img.jpeg",
                "mimeType": "image/jpeg",
                "fileName": "photo.jpeg",
            },
        },
    )
    event = GreenEventAdapter().parse(payload)
    assert isinstance(event, ProviderMessageEvent)
    assert event.kind is MessageKind.IMAGE
    assert event.text == "look at this"
    assert (
        event.media_download_url
        == "https://api.green-api.com/waInstance123/file/img.jpeg"
    )
    assert event.media_mime_type == "image/jpeg"
    assert event.media_file_name == "photo.jpeg"


def test_parse_document_message_populates_media_fields():
    payload = _base(
        "incomingMessageReceived",
        chatId="9725@c.us",
        idMessage="m-doc",
        messageData={
            "typeMessage": "documentMessage",
            "caption": "the report",
            "fileMessageData": {
                "downloadUrl": "https://api.green-api.com/waInstance123/file/report.pdf",
                "mimeType": "application/pdf",
                "fileName": "report.pdf",
            },
        },
    )
    event = GreenEventAdapter().parse(payload)
    assert isinstance(event, ProviderMessageEvent)
    assert event.kind is MessageKind.DOCUMENT
    assert event.text == "the report"
    assert (
        event.media_download_url
        == "https://api.green-api.com/waInstance123/file/report.pdf"
    )
    assert event.media_mime_type == "application/pdf"
    assert event.media_file_name == "report.pdf"


def test_parse_video_message_populates_media_fields():
    payload = _base(
        "incomingMessageReceived",
        chatId="9725@c.us",
        idMessage="m-video",
        messageData={
            "typeMessage": "videoMessage",
            "caption": "clip",
            "fileMessageData": {
                "downloadUrl": "https://api.green-api.com/waInstance123/file/clip.mp4",
                "mimeType": "video/mp4",
                "fileName": "clip.mp4",
            },
        },
    )
    event = GreenEventAdapter().parse(payload)
    assert isinstance(event, ProviderMessageEvent)
    assert event.kind is MessageKind.VIDEO
    assert (
        event.media_download_url
        == "https://api.green-api.com/waInstance123/file/clip.mp4"
    )
    assert event.media_mime_type == "video/mp4"
    assert event.media_file_name == "clip.mp4"


def test_parse_placeholder_media_url_is_ignored():
    payload = _base(
        "incomingMessageReceived",
        chatId="9725@c.us",
        idMessage="m-placeholder",
        messageData={
            "typeMessage": "documentMessage",
            "fileMessageData": {
                "downloadUrl": "{{SWE002}}",
                "mimeType": "application/pdf",
                "fileName": "report.pdf",
            },
        },
    )
    event = GreenEventAdapter().parse(payload)
    assert isinstance(event, ProviderMessageEvent)
    assert event.media_download_url is None
    assert event.media_mime_type == "application/pdf"
    assert event.media_file_name == "report.pdf"


def test_parse_text_message_has_no_media_fields():
    payload = _base(
        "incomingMessageReceived",
        chatId="c",
        idMessage="m",
        messageData={"typeMessage": "textMessage", "textMessage": "hi"},
    )
    event = GreenEventAdapter().parse(payload)
    assert isinstance(event, ProviderMessageEvent)
    assert event.media_download_url is None
    assert event.media_mime_type is None
    assert event.media_file_name is None


def test_parse_audio_message_populates_audio_fields():
    payload = _base(
        "incomingMessageReceived",
        chatId="9725@c.us",
        idMessage="m-audio",
        messageData={
            "typeMessage": "audioMessage",
            "fileMessageData": {
                "downloadUrl": "https://api.green-api.com/waInstance123/file/abc.ogg",
                "mimeType": "audio/ogg",
                "fileName": "voice-message.ogg",
            },
        },
    )
    event = GreenEventAdapter().parse(payload)
    assert isinstance(event, ProviderMessageEvent)
    assert event.kind is MessageKind.AUDIO
    assert event.text is None
    assert (
        event.media_download_url
        == "https://api.green-api.com/waInstance123/file/abc.ogg"
    )
    assert event.media_mime_type == "audio/ogg"
    assert event.media_file_name == "voice-message.ogg"


def test_parse_audio_message_missing_file_data_returns_none_audio_fields():
    payload = _base(
        "incomingMessageReceived",
        chatId="9725@c.us",
        idMessage="m-audio",
        messageData={"typeMessage": "audioMessage"},
    )
    event = GreenEventAdapter().parse(payload)
    assert isinstance(event, ProviderMessageEvent)
    assert event.kind is MessageKind.AUDIO
    assert event.media_download_url is None
    assert event.media_mime_type is None
    assert event.media_file_name is None


def test_parse_quoted_message_extracts_text():
    payload = _base(
        "incomingMessageReceived",
        chatId="c",
        idMessage="m",
        messageData={"typeMessage": "quotedMessage", "textMessage": "reply text"},
    )
    event = GreenEventAdapter().parse(payload)
    assert isinstance(event, ProviderMessageEvent)
    assert event.kind is MessageKind.TEXT
    assert event.text == "reply text"


def test_parse_timestamp_millis_converted_to_utc():
    payload = _base(
        "incomingMessageReceived",
        chatId="c",
        idMessage="m",
        timestamp=1700000000000,  # millis
        messageData={"typeMessage": "textMessage", "textMessage": "x"},
    )
    event = GreenEventAdapter().parse(payload)
    assert isinstance(event, ProviderMessageEvent)
    assert event.timestamp == datetime.fromtimestamp(1700000000, timezone.utc)
    assert event.timestamp.tzinfo is timezone.utc


def test_parse_invalid_timestamp_falls_back_to_now_utc():
    payload = _base(
        "incomingMessageReceived",
        chatId="c",
        idMessage="m",
        timestamp="not-a-number",
        messageData={"typeMessage": "textMessage", "textMessage": "x"},
    )
    event = GreenEventAdapter().parse(payload)
    assert isinstance(event, ProviderMessageEvent)
    assert event.timestamp.tzinfo is timezone.utc


def test_parse_missing_timestamp_falls_back_to_now_utc():
    payload = {
        "typeWebhook": "incomingMessageReceived",
        "instanceData": {"idInstance": 123},
        "chatId": "c",
        "idMessage": "m",
        "messageData": {"typeMessage": "textMessage", "textMessage": "x"},
    }
    event = GreenEventAdapter().parse(payload)
    assert isinstance(event, ProviderMessageEvent)
    assert event.timestamp.tzinfo is timezone.utc


def test_parse_message_missing_chat_id_returns_none():
    payload = _base(
        "incomingMessageReceived",
        idMessage="m",
        messageData={"typeMessage": "textMessage", "textMessage": "x"},
    )
    assert GreenEventAdapter().parse(payload) is None


def test_parse_message_missing_id_message_returns_none():
    payload = _base(
        "incomingMessageReceived",
        chatId="c",
        messageData={"typeMessage": "textMessage", "textMessage": "x"},
    )
    assert GreenEventAdapter().parse(payload) is None


def test_parse_message_missing_message_data_returns_none():
    payload = _base("incomingMessageReceived", chatId="c", idMessage="m")
    assert GreenEventAdapter().parse(payload) is None


def test_parse_status_missing_id_message_returns_none():
    payload = _base("outgoingMessageStatus", messageData={"statusWebhook": "delivered"})
    assert GreenEventAdapter().parse(payload) is None


def test_parse_status_missing_status_returns_none():
    payload = _base("outgoingMessageStatus", idMessage="m", messageData={})
    assert GreenEventAdapter().parse(payload) is None


def test_parse_state_missing_instance_data_returns_none():
    payload = {"typeWebhook": "stateInstanceChanged", "timestamp": 1700000000}
    assert GreenEventAdapter().parse(payload) is None


def test_parse_id_instance_as_int_is_stringified():
    payload = _base(
        "incomingMessageReceived",
        chatId="c",
        idMessage="m",
        messageData={"typeMessage": "textMessage", "textMessage": "x"},
    )
    event = GreenEventAdapter().parse(payload)
    assert isinstance(event, ProviderMessageEvent)
    assert event.connection.provider_connection_id == "123"


def test_event_has_no_raw_field():
    import dataclasses

    for cls in (
        ProviderMessageEvent,
        ProviderMessageStatusEvent,
        ProviderConnectionStateChanged,
    ):
        fields = {f.name for f in dataclasses.fields(cls)}
        assert "raw" not in fields
        assert "user_id" not in fields


def test_event_has_event_id_field():
    import dataclasses

    for cls in (
        ProviderMessageEvent,
        ProviderMessageStatusEvent,
        ProviderConnectionStateChanged,
    ):
        fields = {f.name for f in dataclasses.fields(cls)}
        assert "event_id" in fields


# --- event_id semantics: dedupe notifications, not messages ---------------


def test_status_events_same_message_different_status_have_different_event_ids():
    sent = GreenEventAdapter().parse(
        _base(
            "outgoingMessageStatus",
            idMessage="m3",
            messageData={"statusWebhook": "sent"},
        )
    )
    delivered = GreenEventAdapter().parse(
        _base(
            "outgoingMessageStatus",
            idMessage="m3",
            messageData={"statusWebhook": "delivered"},
        )
    )
    read = GreenEventAdapter().parse(
        _base(
            "outgoingMessageStatus",
            idMessage="m3",
            messageData={"statusWebhook": "read"},
        )
    )
    assert isinstance(sent, ProviderMessageStatusEvent)
    assert isinstance(delivered, ProviderMessageStatusEvent)
    assert isinstance(read, ProviderMessageStatusEvent)
    assert sent.event_id != delivered.event_id
    assert delivered.event_id != read.event_id
    assert sent.event_id != read.event_id


def test_message_event_and_status_event_same_message_have_different_event_ids():
    msg = GreenEventAdapter().parse(
        _base(
            "outgoingAPIMessageReceived",
            chatId="c",
            idMessage="m3",
            messageData={"typeMessage": "textMessage", "textMessage": "x"},
        )
    )
    status = GreenEventAdapter().parse(
        _base(
            "outgoingMessageStatus",
            idMessage="m3",
            messageData={"statusWebhook": "sent"},
        )
    )
    assert isinstance(msg, ProviderMessageEvent)
    assert isinstance(status, ProviderMessageStatusEvent)
    assert msg.event_id != status.event_id


def test_state_events_same_state_different_timestamp_have_different_event_ids():
    first = GreenEventAdapter().parse(
        _base(
            "stateInstanceChanged",
            instanceData={"idInstance": 123, "stateInstance": "authorized"},
            timestamp=1700000000,
        )
    )
    second = GreenEventAdapter().parse(
        _base(
            "stateInstanceChanged",
            instanceData={"idInstance": 123, "stateInstance": "authorized"},
            timestamp=1700001000,
        )
    )
    assert isinstance(first, ProviderConnectionStateChanged)
    assert isinstance(second, ProviderConnectionStateChanged)
    assert first.event_id != second.event_id


def test_state_events_different_state_same_timestamp_have_different_event_ids():
    a = GreenEventAdapter().parse(
        _base(
            "stateInstanceChanged",
            instanceData={"idInstance": 123, "stateInstance": "authorized"},
            timestamp=1700000000,
        )
    )
    b = GreenEventAdapter().parse(
        _base(
            "stateInstanceChanged",
            instanceData={"idInstance": 123, "stateInstance": "sleepMode"},
            timestamp=1700000000,
        )
    )
    assert isinstance(a, ProviderConnectionStateChanged)
    assert isinstance(b, ProviderConnectionStateChanged)
    assert a.event_id != b.event_id


def test_duplicate_state_event_same_payload_has_same_event_id():
    payload = _base(
        "stateInstanceChanged",
        instanceData={"idInstance": 123, "stateInstance": "authorized"},
        timestamp=1700000000,
    )
    first = GreenEventAdapter().parse(payload)
    second = GreenEventAdapter().parse(payload)
    assert isinstance(first, ProviderConnectionStateChanged)
    assert isinstance(second, ProviderConnectionStateChanged)
    assert first.event_id == second.event_id


def test_duplicate_message_event_same_payload_has_same_event_id():
    payload = _base(
        "incomingMessageReceived",
        chatId="c",
        idMessage="m1",
        messageData={"typeMessage": "textMessage", "textMessage": "hi"},
    )
    first = GreenEventAdapter().parse(payload)
    second = GreenEventAdapter().parse(payload)
    assert isinstance(first, ProviderMessageEvent)
    assert isinstance(second, ProviderMessageEvent)
    assert first.event_id == second.event_id


def test_parse_status_with_non_dict_message_data_returns_none():
    payload = _base("outgoingMessageStatus", idMessage="m", messageData="not-a-dict")
    assert GreenEventAdapter().parse(payload) is None


def test_parse_state_with_non_dict_instance_data_returns_none():
    # _connection_ref validates instanceData before _state_event is reached,
    # so a non-dict instanceData is rejected at the parse() level.
    payload = {
        "typeWebhook": "stateInstanceChanged",
        "instanceData": "not-a-dict",
        "timestamp": 1700000000,
    }
    assert GreenEventAdapter().parse(payload) is None


def test_parse_extended_text_without_text_falls_back_to_text_message():
    payload = _base(
        "incomingMessageReceived",
        chatId="c",
        idMessage="m",
        messageData={
            "typeMessage": "extendedTextMessage",
            "extendedTextMessage": {"description": "no text field"},
            "textMessage": "fallback",
        },
    )
    event = GreenEventAdapter().parse(payload)
    assert isinstance(event, ProviderMessageEvent)
    assert event.text == "fallback"


def test_parse_extended_text_without_text_or_fallback_returns_none_text():
    payload = _base(
        "incomingMessageReceived",
        chatId="c",
        idMessage="m",
        messageData={
            "typeMessage": "extendedTextMessage",
            "extendedTextMessage": {"description": "no text"},
        },
    )
    event = GreenEventAdapter().parse(payload)
    assert isinstance(event, ProviderMessageEvent)
    assert event.text is None


def test_parse_extended_text_with_non_dict_ext_falls_back_to_text_message():
    payload = _base(
        "incomingMessageReceived",
        chatId="c",
        idMessage="m",
        messageData={
            "typeMessage": "extendedTextMessage",
            "extendedTextMessage": "not-a-dict",
            "textMessage": "fallback",
        },
    )
    event = GreenEventAdapter().parse(payload)
    assert isinstance(event, ProviderMessageEvent)
    assert event.text == "fallback"


def test_parse_non_text_message_without_caption_returns_none_text():
    payload = _base(
        "incomingMessageReceived",
        chatId="c",
        idMessage="m",
        messageData={"typeMessage": "imageMessage"},  # no caption
    )
    event = GreenEventAdapter().parse(payload)
    assert isinstance(event, ProviderMessageEvent)
    assert event.text is None


def test_parse_status_with_status_in_payload_root_not_message_data():
    payload = _base(
        "outgoingMessageStatus",
        idMessage="m",
        status="read",  # root-level status fallback
        messageData={},
    )
    event = GreenEventAdapter().parse(payload)
    assert isinstance(event, ProviderMessageStatusEvent)
    assert event.status == "read"


def test_parse_message_with_chat_id_in_message_data_when_root_missing():
    payload = {
        "typeWebhook": "incomingMessageReceived",
        "instanceData": {"idInstance": 123},
        "idMessage": "m",
        "timestamp": 1700000000,
        "messageData": {
            "typeMessage": "textMessage",
            "textMessage": "x",
            "chatId": "from-md@c.us",
        },
    }
    event = GreenEventAdapter().parse(payload)
    assert isinstance(event, ProviderMessageEvent)
    assert event.chat_id == "from-md@c.us"


def test_parse_text_message_nested_green_api_format():
    """Real Green API nests text under textMessageData.textMessage."""
    payload = _base(
        "incomingMessageReceived",
        chatId="9725@c.us",
        idMessage="m_nested",
        messageData={
            "typeMessage": "textMessage",
            "textMessageData": {"textMessage": "יש מצב לחמישי?"},
        },
    )
    event = GreenEventAdapter().parse(payload)
    assert isinstance(event, ProviderMessageEvent)
    assert event.text == "יש מצב לחמישי?"


def test_parse_sender_data_extracts_names():
    """Real Green API format: chatId and names under senderData."""
    payload = _base(
        "incomingMessageReceived",
        chatId="9725@c.us",
        idMessage="m_sender",
        messageData={
            "typeMessage": "textMessage",
            "textMessageData": {"textMessage": "מה קורה?"},
        },
    )
    # Add senderData (real Green API format).
    payload["senderData"] = {
        "chatId": "972501234567@c.us",
        "sender": "972501234567@c.us",
        "chatName": "Dana",
        "senderName": "Dana",
        "senderContactName": "Dana Cohen",
    }
    event = GreenEventAdapter().parse(payload)
    assert isinstance(event, ProviderMessageEvent)
    assert event.chat_id == "972501234567@c.us"
    assert event.chat_name == "Dana"
    assert event.sender_name == "Dana"
    assert event.sender_id == "972501234567@c.us"
    assert event.text == "מה קורה?"


def test_parse_sender_data_prefers_senderName_over_contactName():
    """senderName takes priority over senderContactName."""
    payload = _base(
        "incomingMessageReceived",
        chatId="9725@c.us",
        idMessage="m_priority",
        messageData={
            "typeMessage": "textMessage",
            "textMessageData": {"textMessage": "hi"},
        },
    )
    payload["senderData"] = {
        "chatId": "9725@c.us",
        "sender": "9725@c.us",
        "chatName": "Chat Name",
        "senderName": "Sender Name",
        "senderContactName": "Contact Name",
    }
    event = GreenEventAdapter().parse(payload)
    assert event.sender_name == "Sender Name"
    assert event.chat_name == "Chat Name"


def test_parse_no_sender_data_falls_back_to_top_level():
    """Older/test format without senderData still works."""
    payload = _base(
        "incomingMessageReceived",
        chatId="9725@c.us",
        idMessage="m_fallback",
        messageData={
            "typeMessage": "textMessage",
            "textMessage": "hello",
        },
    )
    event = GreenEventAdapter().parse(payload)
    assert event.chat_id == "9725@c.us"
    assert event.chat_name is None
    assert event.sender_name is None
    assert event.sender_id is None
