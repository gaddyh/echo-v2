"""Tests for the GOWS envelope parser (adapter boundary).

Uses envelope shapes captured from the real canary batches (Nov 2026):
Go-style top-level keys (``Info``/``Message``), protobuf-style inner keys
(``conversation``, ``audioMessage``), LID chats, PTT voice notes, and
group messages.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

import pytest

from echo_v2.domain.waha import WahaInboxMessage
from echo_v2.ports.whatsapp import MessageDirection, MessageKind, MessageSource
from echo_v2.services.waha_messages import extract_media, parse_envelope

NOW = datetime(2026, 11, 26, 22, 5, 12, tzinfo=timezone.utc)


def _row(
    data: dict[str, Any], *, session: str = "gaddy-test", message_id: str = "M-1"
) -> WahaInboxMessage:
    return WahaInboxMessage(
        session=session,
        message_id=message_id,
        chat_jid="61280626974807@lid",
        whatsapp_timestamp=NOW,
        from_me=1,
        is_real=1,
        data=json.dumps(data),
        sha256="0" * 64,
        seq=5,
        agent_first_seen_at=NOW,
        batch_id="b-1",
    )


def _info(**overrides: Any) -> dict[str, Any]:
    info = {
        "Chat": "61280626974807@lid",
        "Sender": "61280626974807@lid",
        "IsFromMe": False,
        "IsGroup": False,
        "ID": "M-1",
        "Type": "text",
        "PushName": "גדי",
    }
    info.update(overrides)
    return info


def test_parses_incoming_text_message() -> None:
    row = _row({"Info": _info(), "Message": {"conversation": "נכנסתי למיטה"}})
    event = parse_envelope(row)
    assert event.connection.provider == "waha"
    assert event.connection.provider_connection_id == "gaddy-test"
    assert event.chat_id == "61280626974807@lid"
    assert event.provider_message_id == "M-1"
    assert event.direction is MessageDirection.INBOUND
    assert event.source is None
    assert event.kind is MessageKind.TEXT
    assert event.text == "נכנסתי למיטה"
    assert event.sender_id == "61280626974807@lid"
    assert event.sender_name == "גדי"
    assert event.is_group is False
    assert event.media_reference is None
    assert event.timestamp == NOW
    assert event.event_id == "waha:gaddy-test:M-1"


def test_parses_outgoing_group_text() -> None:
    row = _row(
        {
            "Info": _info(
                Chat="972546610653-1492611986@g.us",
                Sender="21758421798914@lid",
                IsFromMe=True,
                IsGroup=True,
            ),
            "Message": {"conversation": "הי הי"},
        }
    )
    event = parse_envelope(row)
    assert event.direction is MessageDirection.OUTBOUND
    assert event.source is MessageSource.USER
    assert event.is_group is True
    assert event.chat_id.endswith("@g.us")


def test_parses_extended_text() -> None:
    row = _row(
        {
            "Info": _info(),
            "Message": {"extendedTextMessage": {"text": "see https://example.com"}},
        }
    )
    event = parse_envelope(row)
    assert event.kind is MessageKind.TEXT
    assert event.text == "see https://example.com"


def test_parses_ptt_audio_with_media_reference() -> None:
    row = _row(
        {
            "Info": _info(IsFromMe=True, Type="media"),
            "Message": {
                "audioMessage": {
                    "URL": "https://mmg.whatsapp.net/v/t62.7117-24/fake",
                    "mediaKey": "bWVkaWFLZXk=",
                    "fileLength": "7023",
                    "fileSHA256": "c2hhMjU2=",
                    "mimetype": "audio/ogg; codecs=opus",
                    "seconds": 3,
                    "PTT": True,
                }
            },
        }
    )
    event = parse_envelope(row)
    assert event.kind is MessageKind.AUDIO
    assert event.text is None  # no caption on audio
    assert event.media_reference == "waha:gaddy-test:M-1"
    assert event.media_download_url is None
    assert event.media_mime_type == "audio/ogg; codecs=opus"
    assert event.media_size == 7023

    media = extract_media(row)
    assert media is not None
    assert media.media_type == "audio"
    assert media.url == "https://mmg.whatsapp.net/v/t62.7117-24/fake"
    assert media.media_key == "bWVkaWFLZXk="
    assert media.file_length == 7023  # string in the envelope, parsed to int
    assert media.file_sha256 == "c2hhMjU2="


def test_parses_image_with_caption_as_text() -> None:
    row = _row(
        {
            "Info": _info(Type="media"),
            "Message": {
                "imageMessage": {
                    "URL": "https://mmg.whatsapp.net/v/img",
                    "mediaKey": "a2V5",
                    "fileLength": 1234,
                    "fileSHA256": "aGFzaA==",
                    "mimetype": "image/jpeg",
                    "caption": "look at this",
                }
            },
        }
    )
    event = parse_envelope(row)
    assert event.kind is MessageKind.IMAGE
    assert event.text == "look at this"
    assert event.media_reference == "waha:gaddy-test:M-1"


def test_parses_document_with_file_name() -> None:
    row = _row(
        {
            "Info": _info(Type="media"),
            "Message": {
                "documentMessage": {
                    "URL": "https://mmg.whatsapp.net/v/doc",
                    "mediaKey": "a2V5",
                    "fileLength": 99,
                    "fileSHA256": "aGFzaA==",
                    "mimetype": "application/pdf",
                    "fileName": "report.pdf",
                }
            },
        }
    )
    event = parse_envelope(row)
    assert event.kind is MessageKind.DOCUMENT
    assert event.media_file_name == "report.pdf"
    assert event.media_size == 99


def test_message_null_maps_to_other() -> None:
    row = _row({"Info": _info(), "Message": None})
    event = parse_envelope(row)
    assert event.kind is MessageKind.OTHER
    assert event.text is None
    assert event.media_reference is None
    assert extract_media(row) is None


def test_media_without_url_or_key_is_not_media() -> None:
    row = _row(
        {
            "Info": _info(Type="media"),
            "Message": {"audioMessage": {"mimetype": "audio/ogg", "seconds": 2}},
        }
    )
    event = parse_envelope(row)
    assert event.kind is MessageKind.AUDIO
    assert event.media_reference is None  # fundamentally unavailable


def test_history_sync_envelope_sets_flag() -> None:
    row = _row(
        {
            "Info": _info(),
            "Message": {"conversation": "very old message"},
            # whatsmeow serializes the reconstructed WebMessageInfo here for
            # history-sync deliveries; live pushes leave it null/absent.
            "SourceWebMsg": {
                "key": {"ID": "M-1", "remoteJID": "61280626974807@lid"},
                "message": {"conversation": "very old message"},
            },
        }
    )
    assert parse_envelope(row).is_history_sync is True


def test_live_envelope_is_not_history_sync() -> None:
    row = _row({"Info": _info(), "Message": {"conversation": "hi"}})
    assert parse_envelope(row).is_history_sync is False

    row_null = _row(
        {"Info": _info(), "Message": {"conversation": "hi"}, "SourceWebMsg": None}
    )
    assert parse_envelope(row_null).is_history_sync is False


@pytest.mark.parametrize("marker", ["", {}, 0, False])
def test_malformed_source_web_msg_defaults_to_live(marker: Any) -> None:
    """Ambiguous origin metadata must never suppress a message."""
    row = _row(
        {"Info": _info(), "Message": {"conversation": "hi"}, "SourceWebMsg": marker}
    )
    assert parse_envelope(row).is_history_sync is False


def test_invalid_json_raises() -> None:
    row = _row({"Info": _info()})
    object.__setattr__(row, "data", "{not json")
    with pytest.raises(ValueError, match="not valid JSON"):
        parse_envelope(row)


# --- AI-assistant (@bot) conversations -------------------------------------
# Shapes verified against the parked waha-01 Meta AI rows (2026-12-26):
# a digits-only ``@bot`` chat JID, ``richResponseMessage`` bot replies
# and non-real MESSAGE_EDIT protocol events streaming the reply edits.

BOT_CHAT = "867051314767696@bot"


def _bot_info(**overrides: Any) -> dict[str, Any]:
    return _info(Chat=BOT_CHAT, Sender=BOT_CHAT, IsGroup=False, **overrides)


def test_parses_bot_rich_response_reply() -> None:
    row = _row(
        {
            "Info": _bot_info(PushName="Meta AI"),
            "Message": {
                "richResponseMessage": {
                    "messageType": "AI_RICH_RESPONSE_TYPE_STANDARD",
                    "submessages": [
                        {"messageType": "AI_RICH_RESPONSE_TEXT", "messageText": "היי!"},
                        {
                            "messageType": "AI_RICH_RESPONSE_CODE",
                            "codeMetadata": {"codeContent": "print(1)"},
                        },
                        {"messageType": "AI_RICH_RESPONSE_TEXT", "messageText": "ביי"},
                    ],
                }
            },
        }
    )
    event = parse_envelope(row)
    assert event.chat_id == BOT_CHAT
    assert event.sender_id == BOT_CHAT
    assert event.kind is MessageKind.TEXT
    assert event.text == "היי!\nביי"
    assert event.suppress_reason is None


def test_bot_rich_response_without_text_submessages_has_no_text() -> None:
    row = _row(
        {
            "Info": _bot_info(),
            "Message": {
                "richResponseMessage": {
                    "submessages": [
                        {"gridImageMetadata": {"imageUrls": []}},
                    ]
                }
            },
        }
    )
    event = parse_envelope(row)
    assert event.kind is MessageKind.TEXT
    assert event.text is None


def test_malformed_rich_response_is_not_text() -> None:
    row = _row(
        {
            "Info": _bot_info(),
            "Message": {"richResponseMessage": {"submessages": "not-a-list"}},
        }
    )
    event = parse_envelope(row)
    assert event.kind is MessageKind.TEXT
    assert event.text is None


def _edit_row(
    *, type_value: Any = "MESSAGE_EDIT", timestamp_ms: Any = 1795718131000
) -> WahaInboxMessage:
    return _row(
        {
            "Info": _bot_info(MsgBotInfo={"EditTargetID": "3AF0"}),
            "Message": {
                "protocolMessage": {
                    "key": {"remoteJid": BOT_CHAT, "fromMe": False, "id": "3AF0"},
                    "type": type_value,
                    "editedMessage": {"conversation": "edited reply text"},
                    "timestampMs": timestamp_ms,
                }
            },
            "IsReal": False,
        }
    )


def test_protocol_edit_event_parses_as_edit_of_target() -> None:
    """A MESSAGE_EDIT of a bot conversation is a protocol-level edit of
    an EARLIER message (a bot streaming/regenerating its reply): the
    event carries the target message id and the edited content (replace
    semantics) — the consumer applies it to the target, never
    persisting a new conversational message."""
    event = parse_envelope(_edit_row())
    assert event.edit_target_id == "3AF0"
    assert event.text == "edited reply text"
    assert event.suppress_reason is None
    assert event.kind is MessageKind.OTHER


def test_protocol_edit_timestamp_parses_from_digit_string() -> None:
    """GOWS serializes int64 fields as digit strings (the documented
    gotcha): ``timestampMs`` coerces to the edit's ordering timestamp."""
    event = parse_envelope(_edit_row(timestamp_ms="1795718131000"))
    assert event.edit_timestamp == datetime(
        2026, 11, 26, 18, 35, 31, tzinfo=timezone.utc
    )


def test_protocol_edit_timestamp_falls_back_to_row_timestamp() -> None:
    """Without ``timestampMs`` the edit event carries the row's own
    WhatsApp timestamp — the ordering key is never absent."""
    event = parse_envelope(_edit_row(timestamp_ms=None))
    assert event.edit_timestamp == NOW


def test_protocol_edit_garbage_timestamp_falls_back_to_row_timestamp() -> None:
    event = parse_envelope(_edit_row(timestamp_ms="not-a-number"))
    assert event.edit_timestamp == NOW


def test_protocol_edit_numeric_enum_form_recognized() -> None:
    """The wire proto pins MESSAGE_EDIT = 14; proto JSON normally
    renders the enum name, but the numeric form is the same protocol
    value and is recognized identically."""
    event = parse_envelope(_edit_row(type_value=14))
    assert event.edit_target_id == "3AF0"
    assert event.text == "edited reply text"


def test_protocol_edit_target_falls_back_to_msg_bot_info() -> None:
    """``Info.MsgBotInfo.EditTargetID`` (the bot-edit metadata every
    row of the waha-01 incident carried) resolves the target when the
    protocol key is absent."""
    row = _row(
        {
            "Info": _bot_info(MsgBotInfo={"EditTargetID": "3AF0"}),
            "Message": {
                "protocolMessage": {
                    "type": "MESSAGE_EDIT",
                    "editedMessage": {"conversation": "edited reply text"},
                }
            },
            "IsReal": False,
        }
    )
    event = parse_envelope(row)
    assert event.edit_target_id == "3AF0"
    assert event.text == "edited reply text"


def test_protocol_edit_without_resolvable_target_is_suppressed() -> None:
    """A bot edit whose target cannot be resolved is protocol traffic
    with nothing to route: durably received, suppressed, never
    persisted as a conversational message."""
    row = _row(
        {
            "Info": _bot_info(),
            "Message": {
                "protocolMessage": {
                    "type": "MESSAGE_EDIT",
                    "editedMessage": {"conversation": "edited reply text"},
                }
            },
            "IsReal": False,
        }
    )
    event = parse_envelope(row)
    assert event.edit_target_id is None
    assert event.suppress_reason == "protocol_edit"
    assert event.text is None


def test_protocol_edit_edited_rich_response_content_is_extracted() -> None:
    """A bot regenerating its reply edits the rich response in place:
    the edited content extracts through the same rich-response text
    path."""
    row = _row(
        {
            "Info": _bot_info(MsgBotInfo={"EditTargetID": "3AF0"}),
            "Message": {
                "protocolMessage": {
                    "type": "MESSAGE_EDIT",
                    "editedMessage": {
                        "richResponseMessage": {
                            "submessages": [{"messageText": "תשובה מלאה"}]
                        }
                    },
                }
            },
            "IsReal": False,
        }
    )
    event = parse_envelope(row)
    assert event.edit_target_id == "3AF0"
    assert event.text == "תשובה מלאה"


def test_private_chat_protocol_edit_parses_as_edit() -> None:
    """Generic edit support: a MESSAGE_EDIT of a private (non-bot)
    conversation parses as an edit of the target — same contract as a
    bot edit (the consumer applies it in place)."""
    row = _row(
        {
            "Info": _info(MsgBotInfo={"EditTargetID": "3AF0"}),
            "Message": {
                "protocolMessage": {
                    "key": {"remoteJid": "61280626974807@lid", "id": "3AF0"},
                    "type": "MESSAGE_EDIT",
                    "editedMessage": {"conversation": "edited human text"},
                    "timestampMs": 1795718131000,
                }
            },
            "IsReal": False,
        }
    )
    event = parse_envelope(row)
    assert event.edit_target_id == "3AF0"
    assert event.text == "edited human text"
    assert event.edit_timestamp is not None
    assert event.suppress_reason is None


def test_group_protocol_edit_parses_as_edit() -> None:
    row = _row(
        {
            "Info": _info(
                Chat="169776148148341@g.us",
                Sender="21758421798914@lid",
                IsGroup=True,
            ),
            "Message": {
                "protocolMessage": {
                    "key": {"remoteJid": "169776148148341@g.us", "id": "G-7"},
                    "type": "MESSAGE_EDIT",
                    "editedMessage": {"conversation": "edited group text"},
                }
            },
            "IsReal": False,
        }
    )
    event = parse_envelope(row)
    assert event.chat_id == "169776148148341@g.us"
    assert event.edit_target_id == "G-7"
    assert event.text == "edited group text"


def test_newsletter_protocol_edit_keeps_historical_passthrough() -> None:
    """Scope: newsletter channels are one-way — a MESSAGE_EDIT of a
    channel keeps the historical behavior (no suppression, no edit
    extraction, an empty OTHER event)."""
    row = _row(
        {
            "Info": _info(Chat="120363402083931628@newsletter", IsGroup=False),
            "Message": {
                "protocolMessage": {
                    "key": {
                        "remoteJid": "120363402083931628@newsletter",
                        "id": "N-1",
                    },
                    "type": "MESSAGE_EDIT",
                    "editedMessage": {"conversation": "edited post"},
                }
            },
            "IsReal": False,
        }
    )
    event = parse_envelope(row)
    assert event.edit_target_id is None
    assert event.suppress_reason is None
    assert event.text is None
    assert event.kind is MessageKind.OTHER


def test_other_protocol_messages_are_not_edits() -> None:
    """Strict scope: only MESSAGE_EDIT is edit-handled — other protocol
    types (e.g. EPHEMERAL_SETTING) keep the existing ingestion
    behavior."""
    event = parse_envelope(_edit_row(type_value="EPHEMERAL_SETTING"))
    assert event.edit_target_id is None
    assert event.suppress_reason is None
    assert event.text is None


def test_bot_outgoing_text_parses_like_private_chat() -> None:
    row = _row(
        {
            "Info": _bot_info(IsFromMe=True, PushName="גדי"),
            "Message": {"conversation": "ספר לי בדיחה"},
            "DeviceSentMeta": {"destination": BOT_CHAT},
        }
    )
    event = parse_envelope(row)
    assert event.chat_id == BOT_CHAT
    assert event.direction is MessageDirection.OUTBOUND
    assert event.source is MessageSource.USER
    assert event.kind is MessageKind.TEXT
    assert event.text == "ספר לי בדיחה"
    assert event.suppress_reason is None


def test_stable_suppress_marker_wins_over_protocol_edit() -> None:
    """A re-parsed sanitized suppressed row keeps its original marker —
    the EchoStable artifact is authoritative on that payload, and a
    suppressed envelope is never edit-extracted."""
    row = _row(
        {
            "Info": _bot_info(),
            "Message": {
                "protocolMessage": {
                    "type": "MESSAGE_EDIT",
                    "key": {"id": "x"},
                    "editedMessage": {"conversation": "edited"},
                }
            },
            "EchoStable": {"suppress": "excluded_chat"},
        }
    )
    event = parse_envelope(row)
    assert event.suppress_reason == "excluded_chat"
    assert event.edit_target_id is None
    assert event.text is None


def test_non_object_envelope_raises() -> None:
    row = _row({"Info": _info()})
    object.__setattr__(row, "data", "[1, 2]")
    with pytest.raises(TypeError, match="JSON object"):
        parse_envelope(row)


def test_missing_info_raises() -> None:
    row = _row({"Message": {"conversation": "hi"}})
    with pytest.raises(TypeError, match="Info"):
        parse_envelope(row)


def test_extract_media_returns_none_on_bad_json() -> None:
    row = _row({"Info": _info()})
    object.__setattr__(row, "data", "not json")
    assert extract_media(row) is None
