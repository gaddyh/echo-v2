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
    """A protocolMessage MESSAGE_EDIT row in REAL GOWS casing.

    GOWS serializes the message key as ``ID``/``fromMe``/``remoteJID``
    and int64 fields as digit strings under ``timestampMS`` (capital MS)
    — verified against live waha rows (2026-12-26 edit-delivery
    investigation). The former lowercase ``id``/``timestampMs`` shape
    (Baileys-style, used by the original PR #256 fixtures) never
    matched a real GOWS row and is kept only as a compat case below.
    """
    return _row(
        {
            "Info": _bot_info(MsgBotInfo={"EditTargetID": "3AF0"}),
            "Message": {
                "protocolMessage": {
                    "key": {
                        "remoteJID": BOT_CHAT,
                        "fromMe": False,
                        "ID": "3AF0",
                    },
                    "type": type_value,
                    "editedMessage": {"conversation": "edited reply text"},
                    "timestampMS": timestamp_ms,
                }
            },
            "IsReal": False,
        }
    )


def _gows_decrypted_edit_row(
    *,
    type_value: Any = "MESSAGE_EDIT",
    inner_type: Any = "MESSAGE_EDIT",
    timestamp_ms: Any = 1798310586000,
) -> WahaInboxMessage:
    """The engine-decrypted edit row (B-shape) in REAL GOWS casing.

    GOWS re-wraps the engine's decryption output in a synthetic outer
    protocolMessage: ``Message.protocolMessage.editedMessage`` carries
    the SENDER'S original edit envelope (a protocolMessage with its own
    key/timestampMS/editedMessage = the replacement content), and
    ``RawMessage`` preserves the original ciphertext envelope. Shape
    verified live on 2026-12-26 (exp/ENCRYPTED_EDIT_INVESTIGATION.md):
    every non-bot protocolMessage edit row reaching Echo from GOWS
    looks like this.
    """
    return _row(
        {
            "Info": _bot_info(MsgBotInfo={"EditTargetID": "", "EditType": ""}),
            "Message": {
                "protocolMessage": {
                    "key": {
                        "remoteJID": BOT_CHAT,
                        "fromMe": True,
                        "ID": "3AF0",
                    },
                    "type": type_value,
                    "editedMessage": {
                        "messageContextInfo": {"messageSecret": "c2VjcmV0"},
                        "protocolMessage": {
                            "key": {
                                "remoteJID": BOT_CHAT,
                                "fromMe": True,
                                "ID": "3AF0",
                            },
                            "type": inner_type,
                            "timestampMS": timestamp_ms,
                            "editedMessage": {"conversation": "edited reply text"},
                        },
                    },
                }
            },
            "RawMessage": {
                "messageContextInfo": {},
                "secretEncryptedMessage": {
                    "secretEncType": "MESSAGE_EDIT",
                    "encPayload": "ZGF0YQ==",
                    "encIV": "aXY=",
                    "targetMessageKey": {
                        "ID": "3AF0",
                        "fromMe": True,
                        "remoteJID": BOT_CHAT,
                    },
                },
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


def test_protocol_edit_accepts_baileys_style_lowercase_compat() -> None:
    """Lowercase ``key.id``/``timestampMs`` (the pre-fix fixture shape,
    also produced by Baileys-normalized payloads) keeps parsing — the
    fix ADDS the real GOWS casing, it does not replace it."""
    row = _row(
        {
            "Info": _bot_info(),
            "Message": {
                "protocolMessage": {
                    "key": {"remoteJid": BOT_CHAT, "fromMe": False, "id": "3AF0"},
                    "type": "MESSAGE_EDIT",
                    "editedMessage": {"conversation": "edited reply text"},
                    "timestampMs": "1795718131000",
                }
            },
            "IsReal": False,
        }
    )
    event = parse_envelope(row)
    assert event.edit_target_id == "3AF0"
    assert event.text == "edited reply text"
    assert event.edit_timestamp == datetime(
        2026, 11, 26, 18, 35, 31, tzinfo=timezone.utc
    )


def test_gows_decrypted_edit_row_unwraps_nested_envelope() -> None:
    """The engine-decrypted edit row (B-shape, verified live
    2026-12-26): GOWS wraps the sender's original edit envelope in a
    synthetic outer protocolMessage. The INNER envelope is the
    authoritative one — its key.ID resolves the target, its
    timestampMS orders the edit, and its editedMessage carries the
    replacement content. Without the unwrap every such row
    misclassified ``edit_missing_target`` (live-verified: the original
    parser read the outer key with Baileys-style lowercase ``id``)."""
    event = parse_envelope(_gows_decrypted_edit_row())
    assert event.edit_target_id == "3AF0"
    assert event.text == "edited reply text"
    assert event.suppress_reason is None
    assert event.edit_timestamp == datetime(
        2026, 12, 26, 18, 43, 6, tzinfo=timezone.utc
    )


def test_gows_decrypted_edit_row_numeric_enum_forms() -> None:
    """Both envelope levels may render the enum numerically (14) —
    the live capture showed numeric forms on both levels."""
    event = parse_envelope(_gows_decrypted_edit_row(type_value=14, inner_type=14))
    assert event.edit_target_id == "3AF0"
    assert event.text == "edited reply text"


def test_gows_decrypted_edit_row_inner_key_wins() -> None:
    """When the outer and inner keys disagree, the inner (sender's
    original) envelope wins — the outer is GOWS's synthetic wrapper."""
    row = _gows_decrypted_edit_row()
    outer = row.data  # type: ignore[assignment]
    data = json.loads(outer)
    data["Message"]["protocolMessage"]["key"]["ID"] = "WRONG"
    row = _row(data)
    event = parse_envelope(row)
    assert event.edit_target_id == "3AF0"


def test_gows_decrypted_edit_row_missing_inner_timestamp_falls_back() -> None:
    """Without the inner ``timestampMS`` the edit falls back to the
    row's own WhatsApp timestamp (the ordering key is never absent)."""
    event = parse_envelope(_gows_decrypted_edit_row(timestamp_ms=None))
    assert event.edit_timestamp == NOW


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
    """A bot edit whose target cannot be resolved carries the explicit
    ``edit_missing_target`` outcome code: durably received, suppressed,
    never persisted as a conversational message — and never counted as
    history-sync or contentless protocol traffic (the consumer
    completes the claim with a distinct diagnostic outcome)."""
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
    assert event.suppress_reason == "edit_missing_target"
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


# --- Edit outcome classification --------------------------------------------
# Distinguish legitimate empty-content edits, unsupported formats,
# unresolved (absent — never provably empty) content, malformed edits,
# missing target identifiers and end-to-end-encrypted replacement
# content (production evidence 2026-12-26: 156 encrypted edits in the
# 2026-12-20..27 window, 139 with persisted target originals).


def _edit_envelope(
    edited_message: Any,
    *,
    info: dict[str, Any] | None = None,
    chat: str = BOT_CHAT,
) -> WahaInboxMessage:
    return _row(
        {
            "Info": info or _bot_info(MsgBotInfo={"EditTargetID": "3AF0"}),
            "Message": {
                "protocolMessage": {
                    "key": {"remoteJid": chat, "fromMe": False, "id": "3AF0"},
                    "type": "MESSAGE_EDIT",
                    "editedMessage": edited_message,
                    "timestampMs": 1795718131000,
                }
            },
            "IsReal": False,
        }
    )


@pytest.mark.parametrize(
    ("edited", "expected_text"),
    [
        ({"conversation": ""}, ""),
        ({"extendedTextMessage": {"text": ""}}, ""),
        ({"imageMessage": {"caption": ""}}, ""),
        ({"videoMessage": {"caption": ""}}, ""),
        ({"documentMessage": {"caption": ""}}, ""),
        (
            {"richResponseMessage": {"submessages": [{"messageText": ""}]}},
            "",
        ),
    ],
)
def test_verified_empty_content_edits_apply_empty_text(
    edited: Any, expected_text: str
) -> None:
    """An EXPLICIT empty replacement value is an intentional removal
    (a cleared text, a removed caption): the edit is applicable and its
    text is the empty string — never classified stale or contentless."""
    event = parse_envelope(_edit_envelope(edited))
    assert event.edit_target_id == "3AF0"
    assert event.suppress_reason is None
    assert event.text == expected_text


@pytest.mark.parametrize(
    "edited",
    [
        {},
        {"imageMessage": {}},
        {"videoMessage": {}},
        {"extendedTextMessage": {}},
        {"richResponseMessage": {"submessages": []}},
        {"richResponseMessage": {"submessages": [{"grid": {}}]}},
    ],
)
def test_absent_content_is_unresolved_never_empty(edited: Any) -> None:
    """An ABSENT text field is NOT proof of an intentional removal
    (protobuf default omission and trimmed payloads are
    indistinguishable from removal): the edit is classified
    ``edit_unresolved`` — unresolved evidence, never applied as empty and
    never silently discarded."""
    event = parse_envelope(_edit_envelope(edited))
    assert event.edit_target_id is None
    assert event.suppress_reason == "edit_unresolved"
    assert event.text is None


@pytest.mark.parametrize(
    "edited",
    [
        {"stickerMessage": {"stickerSentMe": True}},
        {"audioMessage": {"seconds": 3}},
        {"pollCreationMessage": {"name": "vote"}},
        {"locationMessage": {"degreesLatitude": 1}},
        {"unknownFutureFormat": {"payload": True}},
    ],
)
def test_known_non_text_formats_are_unsupported(edited: Any) -> None:
    """Replacement content in a shape no text can be extracted from is
    ``edit_unsupported`` — a diagnostic outcome, never a contentless
    classification and never a stale no-op."""
    event = parse_envelope(_edit_envelope(edited))
    assert event.edit_target_id is None
    assert event.suppress_reason == "edit_unsupported"
    assert event.text is None


@pytest.mark.parametrize("edited", [None, "not-a-dict", 42])
def test_structurally_invalid_edits_are_malformed(edited: Any) -> None:
    """A structurally invalid replacement payload is ``edit_malformed``
    — a diagnostic outcome, never silently classified contentless."""
    event = parse_envelope(_edit_envelope(edited))
    assert event.edit_target_id is None
    assert event.suppress_reason == "edit_malformed"
    assert event.text is None


@pytest.mark.parametrize(
    "edited",
    [
        {"conversation": 12},
        {"extendedTextMessage": {"text": 7}},
        {"imageMessage": {"caption": []}},
        {"extendedTextMessage": "not-a-dict"},
        {"imageMessage": "not-a-dict"},
        {"richResponseMessage": "not-a-dict"},
    ],
)
def test_wrongly_typed_text_fields_are_malformed(edited: Any) -> None:
    event = parse_envelope(_edit_envelope(edited))
    assert event.edit_target_id is None
    assert event.suppress_reason == "edit_malformed"
    assert event.text is None


def test_edit_missing_edited_message_is_malformed() -> None:
    """A MESSAGE_EDIT without any replacement payload is malformed —
    never an applicable edit and never proof of empty content."""
    row = _row(
        {
            "Info": _bot_info(MsgBotInfo={"EditTargetID": "3AF0"}),
            "Message": {
                "protocolMessage": {
                    "key": {"id": "3AF0"},
                    "type": "MESSAGE_EDIT",
                    "timestampMs": 1795718131000,
                }
            },
            "IsReal": False,
        }
    )
    event = parse_envelope(row)
    assert event.edit_target_id is None
    assert event.suppress_reason == "edit_malformed"
    assert event.text is None


def _encrypted_edit_row(
    *,
    secret_enc_type: Any = "MESSAGE_EDIT",
    chat: str = "120363430286107515@g.us",
    info_edit: Any = "1",
) -> WahaInboxMessage:
    return _row(
        {
            "Info": _info(
                Chat=chat,
                Type="text",
                Edit=info_edit,
                MsgBotInfo={
                    "EditTargetID": "3AF0",
                    "EditType": "1",
                    "EditSenderTimestampMS": "1795718131000",
                    "ClientThreadID": "t-1",
                },
            ),
            "Message": {
                "secretEncryptedMessage": {
                    "secretEncType": secret_enc_type,
                    "encPayload": "aGVsbG8=",
                    "encIV": "AAAAAAAAAAAAAAAA",
                    "targetMessageKey": {
                        "remoteJID": chat,
                        "fromMe": False,
                        "ID": "3AF0",
                    },
                }
            },
            "IsReal": False,
        }
    )


def test_encrypted_edit_is_unresolved_evidence() -> None:
    """An edit whose replacement content is end-to-end encrypted
    (``secretEncryptedMessage`` — production-verified shape: 160 rows in
    the 2026-12-20..27 window, 139 with persisted target originals) is
    ``edit_encrypted`` — UNRESOLVED EVIDENCE, never an applicable edit
    and never a successfully processed message. Whether the provider
    can ever supply the decrypted content is under investigation in the
    WAHA/GOWS lab (whatsmeow implements decryption, but it requires the
    receiving session's stored per-message secret)."""
    event = parse_envelope(_encrypted_edit_row())
    assert event.edit_target_id is None
    assert event.suppress_reason == "edit_encrypted"
    assert event.text is None


def test_encrypted_edit_markerless_form_is_recognized() -> None:
    """The marker-less encrypted edit (no ``secretEncType``, but the
    edit markers ``Info.Edit="1"`` + ``MsgBotInfo.EditTargetID`` — the
    second production-verified shape) is edit-classified too."""
    row = _encrypted_edit_row(secret_enc_type=None)
    event = parse_envelope(row)
    assert event.suppress_reason == "edit_encrypted"
    assert event.edit_target_id is None


def test_encrypted_edit_numeric_enum_form_recognized() -> None:
    """The wire proto pins ``SecretEncType.MESSAGE_EDIT = 2``; the
    numeric form is the same protocol value and is recognized
    identically (GOWS normally renders the enum name string)."""
    row = _encrypted_edit_row(secret_enc_type=2)
    event = parse_envelope(row)
    assert event.suppress_reason == "edit_encrypted"
    assert event.edit_target_id is None


def test_encrypted_non_edit_protocol_traffic_is_not_an_edit() -> None:
    """Other secret-encrypted protocol traffic (e.g. a poll-option add —
    production shape: ``secretEncType="POLL_ADD_OPTION"`` with
    ``Info.Edit=""``) is NOT an edit: it keeps the historical
    contentless OTHER handling, untouched by edit classification."""
    row = _encrypted_edit_row(secret_enc_type="POLL_ADD_OPTION", info_edit="")
    object.__setattr__(
        row, "data", row.data.replace('"Type": "text"', '"Type": "poll"')
    )
    event = parse_envelope(row)
    assert event.suppress_reason is None
    assert event.edit_target_id is None
    assert event.kind is MessageKind.OTHER
    assert event.text is None


def test_newsletter_encrypted_edit_keeps_historical_passthrough() -> None:
    """Newsletter channels keep the historical passthrough for every
    edit form, encrypted included — never edit-classified."""
    row = _encrypted_edit_row(chat="120363402083931628@newsletter")
    event = parse_envelope(row)
    assert event.suppress_reason is None
    assert event.edit_target_id is None
    assert event.kind is MessageKind.OTHER


@pytest.mark.parametrize(
    "chat",
    ["867051314767696@bot", "61280626974807@lid", "120363430286107515@g.us"],
)
def test_unresolved_and_encrypted_outcomes_are_namespace_generic(
    chat: str,
) -> None:
    """The edit outcome classification is identical for private, group
    and AI-assistant conversations (verified for all three
    conversational namespaces)."""
    unresolved = parse_envelope(_edit_envelope({}, chat=chat))
    assert unresolved.suppress_reason == "edit_unresolved"
    encrypted = parse_envelope(_encrypted_edit_row(chat=chat))
    assert encrypted.suppress_reason == "edit_encrypted"


def test_missing_info_raises() -> None:
    row = _row({"Message": {"conversation": "hi"}})
    with pytest.raises(TypeError, match="Info"):
        parse_envelope(row)


def test_extract_media_returns_none_on_bad_json() -> None:
    row = _row({"Info": _info()})
    object.__setattr__(row, "data", "not json")
    assert extract_media(row) is None


# --- Privacy-safe edit recovery fields ---------------------------------------


def test_encrypted_edit_recovery_fields_are_extracted() -> None:
    """An encrypted edit carries privacy-safe recovery fields (the
    opaque target id, the protocol edit timestamp and the CIPHERTEXT
    envelope) so a future authorized re-processing — a decryption
    capability — has its source: the agent deletes its GOWS-side rows
    after ACK, and in stable mode the sanitized row keeps exactly
    these fields."""
    from echo_v2.services.waha_messages import parse_envelope_fields

    fields = parse_envelope_fields(_encrypted_edit_row().data)
    assert fields.suppress_reason == "edit_encrypted"
    assert fields.edit_recovery == {
        "target": "3AF0",
        "edited_at_ms": 1795718131000,
        "secret_enc_type": "MESSAGE_EDIT",
        "enc_payload": "aGVsbG8=",
        "enc_iv": "AAAAAAAAAAAAAAAA",
    }


def test_encrypted_edit_recovery_falls_back_to_msg_bot_info_target() -> None:
    """The marker-less encrypted form (no ``targetMessageKey``) resolves
    the recovery target through ``MsgBotInfo.EditTargetID``."""
    from echo_v2.services.waha_messages import parse_envelope_fields

    row = _row(
        {
            "Info": _info(
                Chat="120363430286107515@g.us",
                Type="text",
                Edit="1",
                MsgBotInfo={
                    "EditTargetID": "FALLBACK-1",
                    "EditSenderTimestampMS": "1795718139000",
                },
            ),
            "Message": {
                "secretEncryptedMessage": {
                    "secretEncType": "MESSAGE_EDIT",
                    "encPayload": "Y2lwaGVydGV4dA==",
                    "encIV": "AQIDBAUG",
                }
            },
            "IsReal": False,
        }
    )
    fields = parse_envelope_fields(row.data)
    assert fields.suppress_reason == "edit_encrypted"
    assert fields.edit_recovery is not None
    assert fields.edit_recovery["target"] == "FALLBACK-1"
    assert fields.edit_recovery["edited_at_ms"] == 1795718139000
    assert fields.edit_recovery["enc_payload"] == "Y2lwaGVydGV4dA=="


def test_unresolved_protocol_edit_recovery_has_no_content() -> None:
    """A protocol edit with an outcome code carries ONLY the opaque
    target id and protocol timestamp in its recovery fields — the
    unvalidated replacement content is never retained."""
    from echo_v2.services.waha_messages import parse_envelope_fields

    fields = parse_envelope_fields(_edit_envelope({}).data)
    assert fields.suppress_reason == "edit_unresolved"
    assert fields.edit_recovery == {"target": "3AF0", "edited_at_ms": 1795718131000}


def test_applicable_and_missing_target_edits_have_no_recovery() -> None:
    """Only outcome-coded edits carry recovery fields: an applicable
    edit needs none (it applied), and a missing-target edit has
    nothing recoverable to retain."""
    from echo_v2.services.waha_messages import parse_envelope_fields

    applied = parse_envelope_fields(_edit_row().data)
    assert applied.edit_target_id == "3AF0"
    assert applied.edit_recovery is None

    missing = parse_envelope_fields(
        _row(
            {
                "Info": _bot_info(),
                "Message": {
                    "protocolMessage": {
                        "type": "MESSAGE_EDIT",
                        "editedMessage": {"conversation": "x"},
                    }
                },
                "IsReal": False,
            }
        ).data
    )
    assert missing.suppress_reason == "edit_missing_target"
    assert missing.edit_recovery is None


# ---------------------------------------------------------------------------
# Shared edit-validation fixtures (upcloud-waha-lab PR #6 parity, round 7):
# the SINGLE source of truth (tests/services/edit_fixtures.py, kept
# verbatim in both repositories - the lab copy is exp/edit_fixtures.py).
# Each case runs through the ACTUAL parser here, and when the lab repo
# is available (LAB_REPO or a sibling ../upcloud-waha-lab) the same
# wire payload is cross-checked against the lab agent's is_good_payload -
# the two implementations must classify every case identically.
# ---------------------------------------------------------------------------


def test_shared_edit_fixtures_parser_classification() -> None:
    """The shared fixtures through the ACTUAL parser: good=True cases
    parse as applicable edits (an extractable target and text, the
    empty string being a verified intentional removal); good=False
    cases classify edit_unresolved / edit_malformed / edit_unsupported
    (or edit_missing_target-free non-applicable) - never applied."""
    from tests.services.edit_fixtures import (
        SHARED_EDIT_CONTENT_FIXTURES,
        shared_fixture_payload,
    )

    for name, content, good in SHARED_EDIT_CONTENT_FIXTURES:
        payload = shared_fixture_payload(content)
        event = parse_envelope(_row(json.loads(payload)))
        if good:
            assert event.edit_target_id is not None, (
                f"fixture {name}: expected an applicable edit"
            )
            assert event.suppress_reason is None
            assert event.text is not None
        else:
            assert event.edit_target_id is None, f"fixture {name}: must never apply"
            assert event.suppress_reason is not None


def test_shared_edit_fixtures_lab_parity() -> None:
    """The reviewer's directive: the SAME shared fixtures against BOTH
    actual implementations. When the upcloud-waha-lab checkout is
    available (LAB_REPO or a sibling ../upcloud-waha-lab), the lab
    agent's is_good_payload must classify every case identically to
    the parser. Skipped when the lab repo is absent (the parser-side
    assertions above still ran)."""
    import importlib.util
    import os
    import sys

    lab_repo = os.environ.get("LAB_REPO") or os.path.join(
        os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
        "upcloud-waha-lab",
    )
    sink_path = os.path.join(lab_repo, "exp", "edit_sink.py")
    if not os.path.isfile(sink_path):
        pytest.skip(
            "no upcloud-waha-lab checkout (set LAB_REPO or place the"
            " checkout at ../upcloud-waha-lab) - the parser-side"
            " fixture assertions still ran"
        )
    spec = importlib.util.spec_from_file_location("lab_edit_sink", sink_path)
    lab_edit_sink = importlib.util.module_from_spec(spec)
    sys.modules.setdefault("lab_edit_sink", lab_edit_sink)
    spec.loader.exec_module(lab_edit_sink)

    from tests.services.edit_fixtures import (
        SHARED_EDIT_CONTENT_FIXTURES,
        shared_fixture_payload,
    )

    for name, content, good in SHARED_EDIT_CONTENT_FIXTURES:
        payload = shared_fixture_payload(content)
        event = parse_envelope(_row(json.loads(payload)))
        echo_good = event.edit_target_id is not None
        agent_good = lab_edit_sink.is_good_payload(payload)
        assert agent_good == good, (
            f"fixture {name}: the lab agent classification must be good={good}"
        )
        assert echo_good == good, (
            f"fixture {name}: the implementations disagree"
            f" (echo={echo_good}, agent={agent_good})"
        )
