"""Builder V2 — Universal Analyzer model-input construction tests."""

from __future__ import annotations

from datetime import datetime, timezone
from uuid import uuid4

import pytest

from echo_v2.domain.guard_simple import SimpleConversation, SimpleConversationMessage
from echo_v2.services.guard_universal_payload import (
    MAX_UNIVERSAL_TEXT_LENGTH,
    UNIVERSAL_CONTEXT_LIMITS,
    build_universal_input,
)

pytestmark = pytest.mark.asyncio
BASE = datetime(2026, 12, 20, 9, 0, tzinfo=timezone.utc)


def msg(
    message_id: str,
    at: datetime,
    *,
    text: str | None = None,
    sender: str = "other",
    is_child: bool = False,
) -> SimpleConversationMessage:
    return SimpleConversationMessage(
        id=message_id,
        sender=sender,
        text=text if text is not None else message_id,
        is_monitored_child=is_child,
        timestamp=at,
    )


def conversation(
    *,
    messages: list[SimpleConversationMessage],
    pending: list[str],
    chat_type: str = "private",
    child_name: str = "Noa",
    chat_id: str = "chat@c.us",
    timezone_name: str = "Asia/Jerusalem",
    window_end: datetime | None = None,
    truncated: bool = False,
) -> SimpleConversation:
    boundary = window_end or (messages[-1].timestamp if messages else BASE)
    return SimpleConversation(
        child_user_id="child",
        child_name=child_name,
        chat_id=chat_id,
        chat_type=chat_type,
        connection_id="connection",
        timezone=timezone_name,
        window_start=BASE,
        window_end=boundary,
        monitored_child_role="child",
        chat_name="Chat name",
        messages=tuple(messages),
        truncated=truncated,
        pending_message_ids=tuple(pending),
    )


def test_sections_exact_separation_and_short_ids() -> None:
    messages = [
        msg("m1", datetime(2026, 12, 20, 8, 0, tzinfo=timezone.utc)),
        msg("m2", datetime(2026, 12, 20, 8, 30, tzinfo=timezone.utc)),
        msg("m3", datetime(2026, 12, 20, 9, 0, tzinfo=timezone.utc)),
    ]
    result = build_universal_input(conversation(messages=messages, pending=["m3"]))
    import json

    payload = json.loads(result.serialized)
    assert [m["id"] for m in payload["previous_messages"]] == ["M1", "M2"]
    assert [m["id"] for m in payload["latest_messages"]] == ["M3"]
    assert result.previous_message_ids == ("m1", "m2")
    assert result.latest_message_ids == ("m3",)
    assert result.short_to_id == {"M1": "m1", "M2": "m2", "M3": "m3"}
    assert result.id_to_short == {"m1": "M1", "m2": "M2", "m3": "M3"}
    assert result.latest_short_ids == {"M3"}
    assert result.input_message_ids == ("m1", "m2", "m3")
    # No accidental duplicates: sections are disjoint and ordered.
    ids = [m["id"] for m in payload["previous_messages"]] + [
        m["id"] for m in payload["latest_messages"]
    ]
    assert len(ids) == len(set(ids)) == 3


def test_private_previous_cap_is_five() -> None:
    messages = [
        msg(f"p{i}", datetime(2026, 12, 20, 7, i, tzinfo=timezone.utc))
        for i in range(8)
    ]
    pending = [
        msg(f"l{i}", datetime(2026, 12, 20, 8, i, tzinfo=timezone.utc))
        for i in range(3)
    ]
    result = build_universal_input(
        conversation(messages=messages + pending, pending=[m.id for m in pending])
    )
    # The five chronological messages immediately preceding the batch.
    assert result.previous_message_ids == ("p3", "p4", "p5", "p6", "p7")
    assert result.previous_context_truncated is True


def test_group_previous_cap_is_ten() -> None:
    messages = [
        msg(f"p{i}", datetime(2026, 12, 20, 7, i, tzinfo=timezone.utc))
        for i in range(12)
    ]
    pending = [
        msg(f"l{i}", datetime(2026, 12, 20, 8, i, tzinfo=timezone.utc))
        for i in range(2)
    ]
    result = build_universal_input(
        conversation(
            messages=messages + pending,
            pending=[m.id for m in pending],
            chat_type="group",
            chat_id="group@g.us",
        )
    )
    assert result.previous_message_ids == tuple(f"p{i}" for i in range(2, 12))
    assert len(result.previous_message_ids) == UNIVERSAL_CONTEXT_LIMITS["group"]


def test_single_latest_message() -> None:
    messages = [msg("m1", BASE)]
    result = build_universal_input(conversation(messages=messages, pending=["m1"]))
    assert result.previous_message_ids == ()
    assert result.latest_message_ids == ("m1",)
    import json

    payload = json.loads(result.serialized)
    assert payload["previous_messages"] == []
    assert len(payload["latest_messages"]) == 1


def test_max_batch_forty_latest() -> None:
    pending = [
        msg(
            f"l{i:02d}", datetime(2026, 12, 20, 8, i // 60, i % 60, tzinfo=timezone.utc)
        )
        for i in range(40)
    ]
    result = build_universal_input(
        conversation(messages=pending, pending=[m.id for m in pending])
    )
    assert len(result.latest_message_ids) == 40
    assert result.latest_message_ids == tuple(m.id for m in pending)
    assert result.latest_short_ids == {f"M{i + 1}" for i in range(40)}


def test_interleaved_processed_messages_are_excluded() -> None:
    # A previously processed message chronologically INSIDE the batch span
    # is neither previous context (not immediately preceding the batch) nor
    # latest (not pending) — it is not serialized.
    interleaved = msg("x", datetime(2026, 12, 20, 8, 40, tzinfo=timezone.utc))
    messages = [
        msg("p1", datetime(2026, 12, 20, 8, 0, tzinfo=timezone.utc)),
        msg("l1", datetime(2026, 12, 20, 8, 30, tzinfo=timezone.utc)),
        interleaved,
        msg("l2", datetime(2026, 12, 20, 9, 0, tzinfo=timezone.utc)),
    ]
    result = build_universal_input(
        conversation(messages=messages, pending=["l1", "l2"])
    )
    assert result.previous_message_ids == ("p1",)
    assert result.latest_message_ids == ("l1", "l2")
    assert "x" not in result.input_message_ids


def test_child_sender_rendered_with_name_marker() -> None:
    messages = [
        msg("m1", BASE, is_child=True),
        msg("m2", datetime(2026, 12, 20, 9, 1, tzinfo=timezone.utc)),
    ]
    result = build_universal_input(conversation(messages=messages, pending=["m2"]))
    import json

    payload = json.loads(result.serialized)
    assert payload["previous_messages"][0]["sender"] == "Noa (monitored child)"
    assert payload["latest_messages"][0]["sender"] == "P1"


def test_identical_display_names_stay_distinct_participants() -> None:
    messages = [
        msg("m1", BASE, sender="Dani"),
        msg("m2", datetime(2026, 12, 20, 9, 1, tzinfo=timezone.utc), sender="Dani (2)"),
        msg("m3", datetime(2026, 12, 20, 9, 2, tzinfo=timezone.utc), sender="Dani"),
    ]
    result = build_universal_input(conversation(messages=messages, pending=["m3"]))
    import json

    payload = json.loads(result.serialized)
    senders = [m["sender"] for m in payload["previous_messages"]] + [
        m["sender"] for m in payload["latest_messages"]
    ]
    # Two distinct participants sharing a display name get distinct P ids.
    assert senders == ["P1", "P2", "P1"]


def test_saved_contact_explicitly_null_for_private_omitted_for_group() -> None:
    import json

    priv = build_universal_input(
        conversation(messages=[msg("m1", BASE)], pending=["m1"], chat_type="private")
    )
    assert json.loads(priv.serialized)["context"]["is_saved_contact"] is None
    group = build_universal_input(
        conversation(
            messages=[msg("m1", BASE)],
            pending=["m1"],
            chat_type="group",
            chat_id="group@g.us",
        )
    )
    assert "is_saved_contact" not in json.loads(group.serialized)["context"]


def test_context_contract_fields() -> None:
    result = build_universal_input(
        conversation(messages=[msg("m1", BASE, is_child=True)], pending=["m1"])
    )
    import json

    context = json.loads(result.serialized)["context"]
    assert context["chat_type"] == "private"
    assert context["chat_name"] == "Chat name"
    assert context["monitored_child_name"] == "Noa"
    assert context["local_datetime"] == "2026-12-20T11:00:00"  # Asia/Jerusalem


def test_local_datetime_uses_boundary_message() -> None:
    messages = [
        msg("m1", datetime(2026, 12, 20, 20, 30, tzinfo=timezone.utc)),
        msg("m2", datetime(2026, 12, 20, 21, 0, tzinfo=timezone.utc)),
    ]
    result = build_universal_input(conversation(messages=messages, pending=["m2"]))
    assert result.local_datetime == "2026-12-20T23:00:00"


def test_date_and_time_rendering_in_chat_timezone() -> None:
    messages = [
        msg(
            "m1",
            datetime(2026, 12, 20, 21, 45, 30, tzinfo=timezone.utc),
        )
    ]
    result = build_universal_input(conversation(messages=messages, pending=["m1"]))
    import json

    message = json.loads(result.serialized)["latest_messages"][0]
    assert message["date"] == "2026-12-20"
    assert message["time"] == "23:45:30"


def test_blank_child_name_rejected_before_any_serialization() -> None:
    messages = [msg("m1", BASE)]
    with pytest.raises(ValueError, match="child name"):
        build_universal_input(
            conversation(messages=messages, pending=["m1"], child_name="  ")
        )


def test_empty_pending_rejected() -> None:
    messages = [msg("m1", BASE)]
    with pytest.raises(ValueError, match="pending"):
        build_universal_input(conversation(messages=messages, pending=[]))


def test_unsupported_chat_type_rejected() -> None:
    messages = [msg("m1", BASE)]
    with pytest.raises(ValueError, match="chat type"):
        build_universal_input(
            conversation(messages=messages, pending=["m1"], chat_type="channel")
        )


def test_missing_pending_message_rejected() -> None:
    messages = [msg("m1", BASE)]
    with pytest.raises(ValueError, match="missing from the analyzer input"):
        build_universal_input(conversation(messages=messages, pending=["other"]))


def test_text_truncated_at_contract_cap() -> None:
    long_text = "א" * (MAX_UNIVERSAL_TEXT_LENGTH + 5)
    messages = [msg("m1", BASE, text=long_text)]
    result = build_universal_input(conversation(messages=messages, pending=["m1"]))
    import json

    message = json.loads(result.serialized)["latest_messages"][0]
    assert len(message["text"]) == MAX_UNIVERSAL_TEXT_LENGTH
    assert result.text_truncated is True


def test_deterministic_serialization_for_identical_input() -> None:
    messages = [
        msg("m1", BASE),
        msg("m2", datetime(2026, 12, 20, 9, 1, tzinfo=timezone.utc)),
    ]
    first = build_universal_input(conversation(messages=messages, pending=["m2"]))
    second = build_universal_input(conversation(messages=messages, pending=["m2"]))
    assert first.serialized == second.serialized


def test_pending_ids_are_persistent_uuids_not_short_ids() -> None:
    real_id = str(uuid4())
    messages = [msg(real_id, BASE)]
    result = build_universal_input(conversation(messages=messages, pending=[real_id]))
    assert result.latest_message_ids == (real_id,)
    assert result.short_to_id["M1"] == real_id


def test_bot_chat_carries_ai_assistant_counterpart_marker() -> None:
    """An @bot chat (WhatsApp's AI-assistant namespace) carries the
    explicit ``chat_counterpart: "ai_assistant"`` context — the
    structural distinction between an AI assistant and a human contact
    (the counterpart is never a suspicious unknown adult merely for
    being unsaved). The pinned cognitive runtime's input validation
    tolerates additional context keys."""
    messages = [msg("m1", BASE, is_child=True)]
    result = build_universal_input(
        conversation(
            messages=messages,
            pending=["m1"],
            chat_id="867051314767696@bot",
        )
    )
    import json

    context = json.loads(result.serialized)["context"]
    assert context["chat_type"] == "private"
    assert context["chat_counterpart"] == "ai_assistant"


def test_non_bot_chats_keep_the_frozen_context_without_marker() -> None:
    """Every non-@bot chat serializes byte-identically to the frozen
    contract — the marker key is absent for private, group and
    newsletter chats."""
    messages = [msg("m1", BASE)]
    import json

    for chat_id, chat_type in (
        ("972508765432@s.whatsapp.net", "private"),
        ("61280626974807@lid", "private"),
        ("group@g.us", "group"),
    ):
        result = build_universal_input(
            conversation(
                messages=messages,
                pending=["m1"],
                chat_id=chat_id,
                chat_type=chat_type,
            )
        )
        assert "chat_counterpart" not in json.loads(result.serialized)["context"]
