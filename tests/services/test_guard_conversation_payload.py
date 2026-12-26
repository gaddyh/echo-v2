"""Tests for the shared Guard conversation serialization contract."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

from echo_v2.domain.guard_simple import SimpleConversation, SimpleConversationMessage
from echo_v2.services.guard_conversation_payload import (
    build_conversation_payload,
    serialize_production_input,
)

NOW = datetime(2026, 12, 12, 10, tzinfo=timezone.utc)


def conversation(**overrides: object) -> SimpleConversation:
    values: dict[str, object] = {
        "child_user_id": "child-1",
        "child_name": "Shay",
        "chat_id": "group@g.us",
        "chat_type": "group",
        "connection_id": "connection-1",
        "timezone": "Asia/Jerusalem",
        "window_start": NOW.replace(hour=0),
        "window_end": NOW,
        "monitored_child_role": "child",
        "messages": (
            SimpleConversationMessage("m1", "דניאל", "יואב אתה בא מחר?"),
            SimpleConversationMessage("m2", "Shay", "כן", is_monitored_child=True),
            SimpleConversationMessage("m3", "other", "fallback participant"),
        ),
    }
    values.update(overrides)
    return SimpleConversation(**values)


def _parse(payload: str) -> dict[str, Any]:
    return json.loads(payload)


def test_both_analyzers_share_the_participant_representation() -> None:
    conv = conversation()
    security = _parse(serialize_production_input(conv, guard_type="security"))
    exposure = _parse(serialize_production_input(conv, guard_type="exposure"))

    assert security["context"] == exposure["context"]
    assert [m["id"] for m in security["messages"]] == [
        m["id"] for m in exposure["messages"]
    ]
    shared_keys = ("id", "sender", "is_monitored_child", "text")
    for security_message, exposure_message in zip(
        security["messages"], exposure["messages"], strict=True
    ):
        assert {key: security_message.get(key) for key in shared_keys} == {
            key: exposure_message.get(key) for key in shared_keys
        }
    # Only the documented per-analyzer extras differ.
    assert "enrichment_status" not in security["messages"][0]
    assert "enrichment_status" in exposure["messages"][0]
    assert "incomplete_media_evidence" in exposure["window"]
    assert "incomplete_media_evidence" not in security["window"]


def test_serialize_production_input_matches_the_analyzer_serializers() -> None:
    # Judges receive the exact corresponding analyzer input by construction.
    from echo_v2.services.guard_exposure_analyzer import (
        _build_user_message as exposure_message,
    )
    from echo_v2.services.guard_simple_analyzer import (
        _build_user_message as security_message,
    )

    conv = conversation()
    assert serialize_production_input(conv, guard_type="security") == security_message(
        conv
    )
    assert serialize_production_input(conv, guard_type="exposure") == exposure_message(
        conv
    )


def test_build_conversation_payload_field_order_and_flag_placement() -> None:
    payload = build_conversation_payload(conversation())

    assert list(payload) == ["context", "messages"]
    assert list(payload["context"]) == ["monitored_child", "chat_type", "timezone"]
    assert list(payload["messages"][0]) == ["id", "sender", "text"]
    assert list(payload["messages"][1]) == [
        "id",
        "sender",
        "is_monitored_child",
        "text",
    ]
    # The flag is present only on the monitored child's message.
    assert payload["messages"][0].get("is_monitored_child") is None
    assert payload["messages"][1]["is_monitored_child"] is True
    assert payload["messages"][2].get("is_monitored_child") is None


def test_build_conversation_payload_omits_child_name_when_unavailable() -> None:
    payload = build_conversation_payload(conversation(child_name="  "))

    assert "monitored_child" not in payload["context"]
    assert list(payload["context"]) == ["chat_type", "timezone"]


def test_build_conversation_payload_never_serializes_identifiers() -> None:
    encoded = json.dumps(build_conversation_payload(conversation()), ensure_ascii=False)

    assert "child-1" not in encoded
    assert "group@g.us" not in encoded
    assert "connection-1" not in encoded


def test_bot_chat_carries_ai_assistant_counterpart_marker() -> None:
    """An @bot chat (WhatsApp's AI-assistant namespace, e.g. Meta AI)
    carries the explicit ``chat_counterpart: "ai_assistant"`` context so
    the analyzer distinguishes an AI assistant from a human contact —
    never a suspicious unknown adult merely for being unsaved."""
    conv = conversation(chat_id="867051314767696@bot", chat_type="private")
    payload = build_conversation_payload(conv)
    assert payload["context"]["chat_counterpart"] == "ai_assistant"
    # Stable prefix keys keep their order; the marker appends last.
    assert list(payload["context"]) == [
        "monitored_child",
        "chat_type",
        "timezone",
        "chat_counterpart",
    ]


def test_non_bot_chats_serialize_byte_identically_without_marker() -> None:
    """Every non-@bot chat keeps the exact historical context — the
    marker key is absent (no serialization change for existing chats)."""
    group = build_conversation_payload(conversation())
    private = build_conversation_payload(
        conversation(chat_id="972508765432@s.whatsapp.net", chat_type="private")
    )
    lid = build_conversation_payload(
        conversation(chat_id="61280626974807@lid", chat_type="private")
    )
    for payload in (group, private, lid):
        assert "chat_counterpart" not in payload["context"]
    assert list(group["context"]) == ["monitored_child", "chat_type", "timezone"]
