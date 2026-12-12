from __future__ import annotations

import json
from collections.abc import Callable
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from echo_v2.domain.guard_simple import SimpleConversation, SimpleConversationMessage
from echo_v2.services.guard_exposure_analyzer import (
    _build_user_message as exposure_input,
)
from echo_v2.services.guard_simple_analyzer import (
    _build_user_message as security_input,
)

NOW = datetime(2026, 12, 1, 12, tzinfo=timezone.utc)
Builder = Callable[[SimpleConversation], str]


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
            SimpleConversationMessage("m1", "other", "First message"),
            SimpleConversationMessage(
                "m2", "Shay", "Second message", is_monitored_child=True
            ),
        ),
    }
    values.update(overrides)
    return SimpleConversation(**values)


def common_prefix_length(left: str, right: str) -> int:
    for index, (left_char, right_char) in enumerate(zip(left, right, strict=False)):
        if left_char != right_char:
            return index
    return min(len(left), len(right))


@pytest.mark.parametrize("builder", [security_input, exposure_input])
def test_dynamic_window_metadata_follows_the_complete_message_history(
    builder: Builder,
) -> None:
    before = builder(conversation())
    after = builder(conversation(window_end=NOW + timedelta(minutes=1)))
    before_payload = json.loads(before)
    after_payload = json.loads(after)

    assert list(before_payload) == ["context", "messages", "window"]
    assert list(before_payload["context"]) == [
        "monitored_child",
        "chat_type",
        "timezone",
    ]
    assert before_payload["context"]["timezone"] == conversation().timezone
    assert before_payload["messages"] == after_payload["messages"]
    assert common_prefix_length(before, after) > before.index('"window"')
    assert after_payload["window"]["end"] != before_payload["window"]["end"]


@pytest.mark.parametrize("builder", [security_input, exposure_input])
def test_appending_message_preserves_existing_serialized_history(
    builder: Builder,
) -> None:
    before = builder(conversation())
    after = builder(
        conversation(
            window_end=NOW + timedelta(minutes=1),
            messages=(
                *conversation().messages,
                SimpleConversationMessage("m3", "other_2", "A new message"),
            ),
        )
    )
    before_messages = json.loads(before)["messages"]
    after_messages = json.loads(after)["messages"]
    prefix_length = common_prefix_length(before, after)

    assert after_messages[: len(before_messages)] == before_messages
    last_message = json.dumps(
        before_messages[-1], ensure_ascii=False, separators=(",", ":")
    )
    assert before[:prefix_length].endswith(last_message)
    assert before[prefix_length] == "]"
    assert after[prefix_length] == ","


@pytest.mark.parametrize("builder", [security_input, exposure_input])
def test_participant_role_reassignment_changes_the_affected_old_message(
    builder: Builder,
) -> None:
    before = builder(
        conversation(
            messages=(
                SimpleConversationMessage("m1", "other", "First message"),
                SimpleConversationMessage("m2", "other_2", "Second message"),
            )
        )
    )
    after = builder(
        conversation(
            messages=(
                SimpleConversationMessage("m1", "other_2", "First message"),
                SimpleConversationMessage("m2", "other_3", "Second message"),
            )
        )
    )

    role_prefix = '"sender":"other'
    divergence = before.index(role_prefix) + len(role_prefix)
    assert common_prefix_length(before, after) == divergence
    assert before[divergence] == '"'
    assert after[divergence] == "_"
    assert json.loads(before)["messages"][0]["sender"] == "other"
    assert json.loads(after)["messages"][0]["sender"] == "other_2"


@pytest.mark.parametrize("builder", [security_input, exposure_input])
def test_edited_message_changes_its_existing_history_position(builder: Builder) -> None:
    before = builder(conversation())
    after = builder(
        conversation(
            messages=(
                SimpleConversationMessage("m1", "other", "Edited message"),
                *conversation().messages[1:],
            )
        )
    )

    text_start = before.index('"text":"') + len('"text":"')
    assert common_prefix_length(before, after) == text_start
    assert json.loads(after)["messages"][0]["text"] == "Edited message"


@pytest.mark.parametrize("builder", [security_input, exposure_input])
def test_media_enrichment_change_is_visible_at_its_message(builder: Builder) -> None:
    pending = conversation(
        messages=(
            SimpleConversationMessage(
                "m1", "other", "Video attached", enrichment_status="processing"
            ),
            *conversation().messages[1:],
        )
    )
    enriched = conversation(
        messages=(
            SimpleConversationMessage(
                "m1",
                "other",
                "Video attached | A person is being mocked",
                enrichment_status="completed",
            ),
            *conversation().messages[1:],
        )
    )
    before = builder(pending)
    after = builder(enriched)
    after_message = json.loads(after)["messages"][0]

    prefix_length = common_prefix_length(before, after)
    assert before[:prefix_length].endswith('"text":"Video attached')
    assert after_message["text"] == "Video attached | A person is being mocked"
    if builder is exposure_input:
        assert after_message["enrichment_status"] == "completed"


@pytest.mark.parametrize("builder", [security_input, exposure_input])
def test_day_rollover_keeps_full_day_window_and_does_not_retain_old_messages(
    builder: Builder,
) -> None:
    next_day = NOW + timedelta(days=1)
    zone = ZoneInfo("Asia/Jerusalem")
    day_start = datetime.combine(
        NOW.astimezone(zone).date(), time.min, tzinfo=zone
    ).astimezone(timezone.utc)
    next_day_start = datetime.combine(
        next_day.astimezone(zone).date(), time.min, tzinfo=zone
    ).astimezone(timezone.utc)
    before = builder(conversation(window_start=day_start))
    after = builder(
        conversation(
            window_start=next_day_start,
            window_end=next_day,
            messages=(SimpleConversationMessage("m3", "other", "Next day"),),
        )
    )
    after_payload = json.loads(after)

    assert after_payload["messages"] == [
        {
            "id": "m3",
            "sender": "other",
            "text": "Next day",
            **({"enrichment_status": None} if builder is exposure_input else {}),
        }
    ]
    assert "m1" not in after
    assert after_payload["window"]["start"] == next_day_start.isoformat()
    assert after_payload["window"]["end"] == next_day.isoformat()
    assert common_prefix_length(before, after) < before.index('"window"')
