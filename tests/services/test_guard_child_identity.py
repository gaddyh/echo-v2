"""Identity-integrity tests for Baseline B conversation construction."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from echo_v2.domain.chat import Message
from echo_v2.persistence.chat_repositories import InMemoryMessageRepository
from echo_v2.ports.whatsapp import MessageDirection
from echo_v2.services.guard_conversation import SimpleGuardConversationBuilder

pytestmark = pytest.mark.asyncio
NOW = datetime(2026, 10, 16, 10, tzinfo=timezone.utc)


def make_message(
    message_id: str,
    *,
    direction: MessageDirection,
    sender_id: str | None,
    connection_id: str = "connection",
    chat_id: str = "chat@c.us",
    sender_name: str | None = None,
    minutes: int = 0,
) -> Message:
    return Message(
        id=message_id,
        user_id="child",
        connection_id=connection_id,
        chat_id=chat_id,
        provider_message_id=f"provider-{message_id}",
        direction=direction,
        sender_id=sender_id,
        sender_name=sender_name,
        timestamp=NOW + timedelta(minutes=minutes),
        text=message_id,
    )


async def build(
    messages: list[Message],
    *,
    child_name: str = "Shay",
    connection_id: str = "connection",
    chat_id: str = "chat@c.us",
    max_messages: int = 100,
    max_new_messages: int = 40,
):
    repository = InMemoryMessageRepository()
    for item in messages:
        await repository.save(item)
    return await SimpleGuardConversationBuilder(
        repository, max_messages=max_messages, max_new_messages=max_new_messages
    ).build(
        child_user_id="child",
        child_name=child_name,
        connection_id=connection_id,
        chat_id=chat_id,
        timezone_name="Asia/Jerusalem",
        as_of=NOW + timedelta(hours=1),
    )


async def test_private_inbound_and_outbound_roles_are_direction_based() -> None:
    conversation = await build(
        [
            make_message(
                "inbound", direction=MessageDirection.INBOUND, sender_id="parent"
            ),
            make_message(
                "outbound", direction=MessageDirection.OUTBOUND, sender_id=None
            ),
        ]
    )

    senders = {message.id: message.sender for message in conversation.messages}
    flags = {
        message.id: message.is_monitored_child for message in conversation.messages
    }
    assert senders == {"inbound": "other", "outbound": "Shay"}
    assert flags == {"inbound": False, "outbound": True}
    assert conversation.identity_verified


async def test_group_participants_have_stable_anonymous_roles() -> None:
    conversation = await build(
        [
            make_message(
                "z",
                direction=MessageDirection.INBOUND,
                sender_id="z",
                chat_id="group@g.us",
            ),
            make_message(
                "a",
                direction=MessageDirection.INBOUND,
                sender_id="a",
                chat_id="group@g.us",
            ),
        ],
        chat_id="group@g.us",
    )

    senders = {message.id: message.sender for message in conversation.messages}
    assert senders == {"z": "other_2", "a": "other"}
    assert not any(message.is_monitored_child for message in conversation.messages)
    assert conversation.identity_verified


async def test_display_names_replace_aliases_when_available() -> None:
    conversation = await build(
        [
            make_message(
                "a-1",
                direction=MessageDirection.INBOUND,
                sender_id="a",
                sender_name="דניאל",
                chat_id="group@g.us",
                minutes=0,
            ),
            make_message(
                "out-1",
                direction=MessageDirection.OUTBOUND,
                sender_id=None,
                chat_id="group@g.us",
                minutes=1,
            ),
            make_message(
                "a-2",
                direction=MessageDirection.INBOUND,
                sender_id="a",
                chat_id="group@g.us",
                minutes=2,
            ),
            make_message(
                "b-1",
                direction=MessageDirection.INBOUND,
                sender_id="b",
                sender_name="נועם",
                chat_id="group@g.us",
                minutes=3,
            ),
        ],
        chat_id="group@g.us",
    )

    senders = {message.id: message.sender for message in conversation.messages}
    assert senders == {
        "a-1": "דניאל",
        "out-1": "Shay",
        "a-2": "דניאל",
        "b-1": "נועם",
    }
    flags = {
        message.id: message.is_monitored_child for message in conversation.messages
    }
    assert flags == {
        "a-1": False,
        "out-1": True,
        "a-2": False,
        "b-1": False,
    }


async def test_participant_without_any_name_keeps_positional_alias() -> None:
    conversation = await build(
        [
            make_message(
                "named",
                direction=MessageDirection.INBOUND,
                sender_id="a",
                sender_name="דניאל",
                chat_id="group@g.us",
            ),
            make_message(
                "unnamed",
                direction=MessageDirection.INBOUND,
                sender_id="b",
                chat_id="group@g.us",
                minutes=1,
            ),
        ],
        chat_id="group@g.us",
    )

    senders = {message.id: message.sender for message in conversation.messages}
    # The alias index spans all inbound sender_ids (sorted) — "a" keeps the
    # first slot, so the unnamed participant stays "other_2" regardless of
    # the other participant's name availability.
    assert senders == {"named": "דניאל", "unnamed": "other_2"}


async def test_first_non_empty_name_wins_across_the_participant_messages() -> None:
    conversation = await build(
        [
            make_message(
                "a-1",
                direction=MessageDirection.INBOUND,
                sender_id="a",
                chat_id="group@g.us",
            ),
            make_message(
                "a-2",
                direction=MessageDirection.INBOUND,
                sender_id="a",
                sender_name="Later Name",
                chat_id="group@g.us",
                minutes=1,
            ),
            make_message(
                "a-3",
                direction=MessageDirection.INBOUND,
                sender_id="a",
                sender_name="Even Later",
                chat_id="group@g.us",
                minutes=2,
            ),
        ],
        chat_id="group@g.us",
    )

    senders = {message.id: message.sender for message in conversation.messages}
    # One label per participant: the first non-empty name in the window,
    # applied to all of that participant's messages.
    assert senders == {"a-1": "Later Name", "a-2": "Later Name", "a-3": "Later Name"}


async def test_identical_display_names_get_deterministic_suffixes() -> None:
    messages = [
        make_message(
            "a-1",
            direction=MessageDirection.INBOUND,
            sender_id="a",
            sender_name="דניאל",
            chat_id="group@g.us",
            minutes=0,
        ),
        make_message(
            "b-1",
            direction=MessageDirection.INBOUND,
            sender_id="b",
            sender_name="דניאל",
            chat_id="group@g.us",
            minutes=1,
        ),
        make_message(
            "a-2",
            direction=MessageDirection.INBOUND,
            sender_id="a",
            chat_id="group@g.us",
            minutes=2,
        ),
        make_message(
            "c-1",
            direction=MessageDirection.INBOUND,
            sender_id="c",
            sender_name="דניאל",
            chat_id="group@g.us",
            minutes=3,
        ),
    ]
    conversation = await build(messages, chat_id="group@g.us")

    senders = {message.id: message.sender for message in conversation.messages}
    # Chronological first appearance keeps the plain name; later colliding
    # speakers get suffixes; speaker identity is never lost.
    assert senders == {
        "a-1": "דניאל",
        "b-1": "דניאל (2)",
        "a-2": "דניאל",
        "c-1": "דניאל (3)",
    }
    assert not any(message.is_monitored_child for message in conversation.messages)


async def test_suffixes_are_append_stable_for_later_colliders() -> None:
    base = [
        make_message(
            "a-1",
            direction=MessageDirection.INBOUND,
            sender_id="a",
            sender_name="דניאל",
            chat_id="group@g.us",
            minutes=0,
        ),
        make_message(
            "b-1",
            direction=MessageDirection.INBOUND,
            sender_id="b",
            sender_name="דניאל",
            chat_id="group@g.us",
            minutes=1,
        ),
    ]
    before = await build(base, chat_id="group@g.us")
    after = await build(
        [
            *base,
            make_message(
                "c-1",
                direction=MessageDirection.INBOUND,
                sender_id="c",
                sender_name="דניאל",
                chat_id="group@g.us",
                minutes=2,
            ),
        ],
        chat_id="group@g.us",
    )

    before_senders = [message.sender for message in before.messages]
    after_senders = [message.sender for message in after.messages]
    assert before_senders == ["דניאל", "דניאל (2)"]
    assert after_senders == ["דניאל", "דניאל (2)", "דניאל (3)"]


async def test_same_name_as_child_shares_string_flag_distinguishes() -> None:
    conversation = await build(
        [
            make_message(
                "other-shay",
                direction=MessageDirection.INBOUND,
                sender_id="a",
                sender_name="Shay",
                chat_id="group@g.us",
                minutes=0,
            ),
            make_message(
                "child-msg",
                direction=MessageDirection.OUTBOUND,
                sender_id=None,
                chat_id="group@g.us",
                minutes=1,
            ),
        ],
        chat_id="group@g.us",
    )

    senders = {message.id: message.sender for message in conversation.messages}
    flags = {
        message.id: message.is_monitored_child for message in conversation.messages
    }
    # The other participant may share the child's name string; the
    # direction-derived flag — never the name — identifies the child.
    assert senders == {"other-shay": "Shay", "child-msg": "Shay"}
    assert flags == {"other-shay": False, "child-msg": True}


async def test_child_who_never_writes_has_no_flagged_messages() -> None:
    conversation = await build(
        [
            make_message(
                "a-1",
                direction=MessageDirection.INBOUND,
                sender_id="a",
                sender_name="דניאל",
                chat_id="group@g.us",
            ),
            make_message(
                "b-1",
                direction=MessageDirection.INBOUND,
                sender_id="b",
                sender_name="נועם",
                chat_id="group@g.us",
                minutes=1,
            ),
        ],
        chat_id="group@g.us",
    )

    assert not any(message.is_monitored_child for message in conversation.messages)
    assert {message.sender for message in conversation.messages} == {"דניאל", "נועם"}


async def test_missing_child_name_falls_back_to_child_label() -> None:
    conversation = await build(
        [
            make_message("out-1", direction=MessageDirection.OUTBOUND, sender_id=None),
            make_message(
                "a-1",
                direction=MessageDirection.INBOUND,
                sender_id="a",
                sender_name="דניאל",
                minutes=1,
            ),
        ],
        child_name="",
    )

    senders = {message.id: message.sender for message in conversation.messages}
    flags = {
        message.id: message.is_monitored_child for message in conversation.messages
    }
    assert senders == {"out-1": "child", "a-1": "דניאל"}
    assert flags == {"out-1": True, "a-1": False}


async def test_unattributed_inbound_gets_unknown_participant_label() -> None:
    conversation = await build(
        [
            make_message(
                "a-1",
                direction=MessageDirection.INBOUND,
                sender_id="a",
                sender_name="דניאל",
            ),
            make_message(
                "unknown-1",
                direction=MessageDirection.INBOUND,
                sender_id=None,
                minutes=1,
            ),
            make_message(
                "unknown-2",
                direction=MessageDirection.INBOUND,
                sender_id=None,
                minutes=2,
            ),
        ]
    )

    senders = {message.id: message.sender for message in conversation.messages}
    assert senders == {
        "a-1": "דניאל",
        "unknown-1": "unknown_participant_1",
        "unknown-2": "unknown_participant_2",
    }
    assert not conversation.identity_verified


async def test_echo_like_inbound_message_is_not_relabelled_as_child() -> None:
    conversation = await build(
        [
            make_message(
                "outbound", direction=MessageDirection.OUTBOUND, sender_id=None
            ),
            make_message(
                "echo",
                direction=MessageDirection.INBOUND,
                sender_id="same-text",
                minutes=1,
            ),
        ]
    )

    senders = {message.id: message.sender for message in conversation.messages}
    flags = {
        message.id: message.is_monitored_child for message in conversation.messages
    }
    assert senders == {"outbound": "Shay", "echo": "other"}
    assert flags == {"outbound": True, "echo": False}


async def test_mixed_connections_fail_closed() -> None:
    conversation = await build(
        [
            make_message("one", direction=MessageDirection.INBOUND, sender_id="a"),
            make_message(
                "two",
                direction=MessageDirection.INBOUND,
                sender_id="b",
                connection_id="different-connection",
                minutes=1,
            ),
        ]
    )

    assert not conversation.identity_verified
    assert "connection" in (conversation.identity_reason or "")


async def test_connection_mismatch_hidden_by_cap_still_fails_closed() -> None:
    conversation = await build(
        [
            make_message(
                "old",
                direction=MessageDirection.INBOUND,
                sender_id="a",
                connection_id="different-connection",
            ),
            make_message(
                "new", direction=MessageDirection.INBOUND, sender_id="b", minutes=1
            ),
        ],
        max_messages=1,
        max_new_messages=1,
    )

    assert not conversation.identity_verified
    assert "connection" in (conversation.identity_reason or "")


async def test_bot_chat_builds_as_private_conversation() -> None:
    """An @bot chat (WhatsApp's AI-assistant namespace) builds through
    the Baseline B builder as a PRIVATE conversation: the chat type is
    private (never group/channel), the monitored child keeps the
    direction-derived identity, and the bot counterpart is a regular
    participant label (the analyzer payload carries the structural
    ai-assistant marker — see the payload contract tests)."""
    conversation = await build(
        [
            make_message(
                "prompt",
                direction=MessageDirection.OUTBOUND,
                sender_id=None,
                chat_id="867051314767696@bot",
            ),
            make_message(
                "reply",
                direction=MessageDirection.INBOUND,
                sender_id="867051314767696@bot",
                sender_name="Meta AI",
                chat_id="867051314767696@bot",
            ),
        ],
        chat_id="867051314767696@bot",
    )
    assert conversation.chat_type == "private"
    senders = {message.id: message.sender for message in conversation.messages}
    flags = {
        message.id: message.is_monitored_child for message in conversation.messages
    }
    assert senders == {"prompt": "Shay", "reply": "Meta AI"}
    assert flags == {"prompt": True, "reply": False}
    assert conversation.identity_verified
