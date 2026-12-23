"""GUARD_IDENTITY_MODE — participant-identity passthrough (Phase 1) tests.

Covers the ``GUARD_IDENTITY_MODE`` configuration flag: ``legacy`` (the
default) must keep every existing participant-label derivation
byte-identically, while ``stable_pseudonymized`` must pass incoming
identities through the pipeline verbatim — no alias generation, no
P-renumbering, no disambiguation suffixes, no reassignment by window
composition — while preserving message text, monitored-child
identification, evidence ids and the existing window/analyzer behavior.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from echo_v2.domain.chat import Message
from echo_v2.domain.guard_simple import (
    ChildRole,
    SafetyAssessment,
    SimpleConversation,
    SimpleConversationMessage,
)
from echo_v2.persistence.chat_repositories import InMemoryMessageRepository
from echo_v2.ports.whatsapp import MessageDirection
from echo_v2.services.guard_conversation import (
    GUARD_IDENTITY_MODES,
    IDENTITY_MODE_LEGACY,
    IDENTITY_MODE_STABLE_PSEUDONYMIZED,
    GuardConversationBuilder,
    SimpleGuardConversationBuilder,
    resolve_sender_labels,
)
from echo_v2.services.guard_parent_feedback_review_payload import (
    _reconstruct_universal_input,
    sanitize_conversation_snapshot,
)
from echo_v2.services.guard_universal_adapter import universal_input_hash
from echo_v2.services.guard_universal_payload import build_universal_input
from echo_v2.services.guard_universal_processor import GuardUniversalProcessor

NOW = datetime(2026, 12, 22, 10, tzinfo=timezone.utc)
STABLE = IDENTITY_MODE_STABLE_PSEUDONYMIZED
LEGACY = IDENTITY_MODE_LEGACY


# --------------------------------------------------------------------------
# Configuration parsing
# --------------------------------------------------------------------------


def test_identity_mode_parsing_defaults_to_legacy() -> None:
    from echo_v2.app.main import _parse_guard_identity_mode

    assert _parse_guard_identity_mode(None) == "legacy"
    assert _parse_guard_identity_mode("") == "legacy"
    assert _parse_guard_identity_mode("  Legacy ") == "legacy"
    assert _parse_guard_identity_mode("STABLE_PSEUDONYMIZED") == STABLE
    assert GUARD_IDENTITY_MODES == ("legacy", "stable_pseudonymized")


@pytest.mark.parametrize("value", ["stable", "pseudonymized", "anon", "legacy2", "0"])
def test_identity_mode_parsing_rejects_invalid_values(value: str) -> None:
    from echo_v2.app.main import _parse_guard_identity_mode

    with pytest.raises(RuntimeError, match="Invalid GUARD_IDENTITY_MODE"):
        _parse_guard_identity_mode(value)


def test_identity_mode_constants_are_the_supported_values() -> None:
    assert LEGACY == "legacy"
    assert STABLE == "stable_pseudonymized"


# --------------------------------------------------------------------------
# Fixtures
# --------------------------------------------------------------------------


def make_message(
    message_id: str,
    *,
    direction: MessageDirection,
    sender_id: str | None,
    sender_name: str | None = None,
    chat_id: str = "group@g.us",
    text: str | None = None,
    minutes: int = 0,
) -> Message:
    return Message(
        id=message_id,
        user_id="child",
        connection_id="connection",
        chat_id=chat_id,
        provider_message_id=f"provider-{message_id}",
        direction=direction,
        sender_id=sender_id,
        sender_name=sender_name,
        timestamp=NOW + timedelta(minutes=minutes),
        text=text if text is not None else f"text-{message_id}",
    )


def pseudonymized_day() -> list[Message]:
    """A group-chat day as upstream pseudonymization (Phase 2) persists it.

    Senders carry stable P-style pseudonyms in ``sender_name`` (and opaque
    ids in ``sender_id``); one participant shares the monitored child's
    configured name to pin the direction-based child attribution.
    """
    return [
        make_message(
            "m1",
            direction=MessageDirection.INBOUND,
            sender_id="opaque-a",
            sender_name="P7",
            minutes=0,
        ),
        make_message(
            "m2",
            direction=MessageDirection.OUTBOUND,
            sender_id=None,
            minutes=1,
            text="ילד המנוטר כותב",
        ),
        make_message(
            "m3",
            direction=MessageDirection.INBOUND,
            sender_id="opaque-b",
            sender_name="P3",
            minutes=2,
        ),
        make_message(
            "m4",
            direction=MessageDirection.INBOUND,
            sender_id="opaque-c",
            sender_name="P12",
            minutes=3,
            text="מי זה P7? וגם E3 שאל",
        ),
        make_message(
            "m5",
            direction=MessageDirection.INBOUND,
            sender_id="opaque-d",
            sender_name="Noa",
            minutes=4,
        ),
    ]


async def seed(messages: list[Message]) -> InMemoryMessageRepository:
    repo = InMemoryMessageRepository()
    for item in messages:
        await repo.save(item)
    return repo


async def build_conversation(
    messages: list[Message],
    *,
    identity_mode: str = LEGACY,
    child_name: str = "Noa",
    max_messages: int = 50,
):
    repo = await seed(messages)
    return await SimpleGuardConversationBuilder(
        repo,
        max_messages=max_messages,
        max_new_messages=max_messages,
        identity_mode=identity_mode,
    ).build(
        child_user_id="child",
        child_name=child_name,
        connection_id="connection",
        chat_id=messages[0].chat_id if messages else "group@g.us",
        timezone_name="Asia/Jerusalem",
        as_of=NOW + timedelta(hours=2),
    )


# --------------------------------------------------------------------------
# resolve_sender_labels — legacy unchanged, stable passthrough
# --------------------------------------------------------------------------


def test_resolve_labels_default_equals_explicit_legacy() -> None:
    messages = pseudonymized_day() + [
        make_message(
            "u1",
            direction=MessageDirection.INBOUND,
            sender_id=None,
            minutes=5,
        ),
        make_message(
            "m6",
            direction=MessageDirection.INBOUND,
            sender_id="opaque-e",
            sender_name="P7",
            minutes=6,
        ),
    ]
    assert resolve_sender_labels(messages, "Noa") == resolve_sender_labels(
        messages, "Noa", identity_mode=LEGACY
    )
    # The legacy derivations are still exactly the historical ones: the
    # inbound participant sharing the child's name keeps the plain name
    # (child attribution is the flag, never the name), the second P7 gets
    # the append-stable disambiguation suffix, and the unattributed
    # inbound message gets the numbered unknown marker.
    labels = resolve_sender_labels(messages, "Noa")
    assert [label for label, _ in labels] == [
        "P7",
        "Noa",
        "P3",
        "P12",
        "Noa",
        "unknown_participant_1",
        "P7 (2)",
    ]


def test_resolve_labels_stable_passes_incoming_identities_verbatim() -> None:
    messages = pseudonymized_day()
    labels = resolve_sender_labels(messages, "Noa", identity_mode=STABLE)
    assert [label for label, _ in labels] == ["P7", "Noa", "P3", "P12", "Noa"]
    # Non-sequential identifiers are never renumbered: P7 stays P7 even
    # though P1-P6 never appear in this window.
    assert "P1" not in {label for label, _ in labels}


def test_resolve_labels_stable_keeps_child_flag_and_label() -> None:
    labels = resolve_sender_labels(pseudonymized_day(), "Noa", identity_mode=STABLE)
    flags = [flag for _, flag in labels]
    assert flags == [False, True, False, False, False]
    # The outbound message keeps the configured child label; the inbound
    # participant literally named "Noa" does NOT gain the flag.
    assert labels[1] == ("Noa", True)
    assert labels[4] == ("Noa", False)


def test_resolve_labels_stable_identical_display_names_stay_identical() -> None:
    messages = [
        make_message(
            "a",
            direction=MessageDirection.INBOUND,
            sender_id="opaque-a",
            sender_name="Dana",
            minutes=0,
        ),
        make_message(
            "b",
            direction=MessageDirection.INBOUND,
            sender_id="opaque-b",
            sender_name="Dana",
            minutes=1,
        ),
    ]
    labels = resolve_sender_labels(messages, "Noa", identity_mode=STABLE)
    assert [label for label, _ in labels] == ["Dana", "Dana"]
    # Legacy disambiguates with a suffix; stable passes both through.
    legacy = resolve_sender_labels(messages, "Noa")
    assert [label for label, _ in legacy] == ["Dana", "Dana (2)"]


def test_resolve_labels_stable_falls_back_to_sender_id_verbatim() -> None:
    messages = [
        make_message(
            "named",
            direction=MessageDirection.INBOUND,
            sender_id="opaque-a",
            sender_name="P7",
            minutes=0,
        ),
        make_message(
            "unnamed",
            direction=MessageDirection.INBOUND,
            sender_id="opaque-b",
            sender_name=None,
            minutes=1,
        ),
    ]
    labels = resolve_sender_labels(messages, "Noa", identity_mode=STABLE)
    assert [label for label, _ in labels] == ["P7", "opaque-b"]
    # Legacy generates the positional other_N alias instead.
    legacy = resolve_sender_labels(messages, "Noa")
    assert [label for label, _ in legacy] == ["P7", "other_2"]


async def test_resolve_labels_stable_unattributed_inbound_constant_label() -> None:
    messages = [
        make_message(
            "u1", direction=MessageDirection.INBOUND, sender_id=None, minutes=0
        ),
        make_message(
            "u2", direction=MessageDirection.INBOUND, sender_id=None, minutes=1
        ),
    ]
    labels = resolve_sender_labels(messages, "Noa", identity_mode=STABLE)
    # No per-window numbering — unattributed messages share one constant
    # marker (the identity gate nulls such batches before any LLM call).
    assert [label for label, _ in labels] == [
        "unknown_participant",
        "unknown_participant",
    ]
    legacy = resolve_sender_labels(messages, "Noa")
    assert [label for label, _ in legacy] == [
        "unknown_participant_1",
        "unknown_participant_2",
    ]


def test_resolve_labels_stable_ignores_participant_order() -> None:
    forward = [
        make_message(
            "a",
            direction=MessageDirection.INBOUND,
            sender_id="opaque-a",
            sender_name="P7",
            minutes=0,
        ),
        make_message(
            "b",
            direction=MessageDirection.INBOUND,
            sender_id="opaque-b",
            sender_name="P3",
            minutes=1,
        ),
    ]
    reversed_order = list(reversed(forward))
    forward_labels = resolve_sender_labels(forward, "Noa", identity_mode=STABLE)
    reversed_labels = resolve_sender_labels(reversed_order, "Noa", identity_mode=STABLE)
    assert (
        {label for label, _ in forward_labels}
        == {label for label, _ in reversed_labels}
        == {"P7", "P3"}
    )
    # Legacy numbering is appearance-order dependent for unattributed
    # inbound messages — reversing the window reassigns the numbers (the
    # same message gets a different label from window composition).
    unattributed = [
        make_message(
            "u1", direction=MessageDirection.INBOUND, sender_id=None, minutes=0
        ),
        make_message(
            "u2", direction=MessageDirection.INBOUND, sender_id=None, minutes=1
        ),
    ]
    legacy_forward = resolve_sender_labels(unattributed, "Noa")
    legacy_reversed = resolve_sender_labels(list(reversed(unattributed)), "Noa")
    assert {m.id: label for m, (label, _) in zip(unattributed, legacy_forward)} == {
        "u1": "unknown_participant_1",
        "u2": "unknown_participant_2",
    }
    assert {
        m.id: label
        for m, (label, _) in zip(list(reversed(unattributed)), legacy_reversed)
    } == {
        "u1": "unknown_participant_2",
        "u2": "unknown_participant_1",
    }


def test_resolve_labels_stable_participant_disappearing_and_returning() -> None:
    day = pseudonymized_day()
    # Window without P3's messages, then the full window again.
    without_p3 = [m for m in day if m.sender_id != "opaque-b"]
    full = day
    short_labels = resolve_sender_labels(without_p3, "Noa", identity_mode=STABLE)
    full_labels = resolve_sender_labels(full, "Noa", identity_mode=STABLE)
    assert [label for label, _ in short_labels if label == "P3"] == []
    by_id_short = {m.id: label for m, (label, _) in zip(without_p3, short_labels)}
    by_id_full = {m.id: label for m, (label, _) in zip(full, full_labels)}
    for message_id, label in by_id_short.items():
        assert by_id_full[message_id] == label


def test_resolve_labels_rejects_invalid_mode() -> None:
    with pytest.raises(ValueError, match="identity mode"):
        resolve_sender_labels([], "Noa", identity_mode="pseudonymized")


# --------------------------------------------------------------------------
# SimpleGuardConversationBuilder — window construction + text preservation
# --------------------------------------------------------------------------


async def test_builder_default_equals_explicit_legacy() -> None:
    messages = pseudonymized_day()
    default = await build_conversation(messages)
    explicit = await build_conversation(messages, identity_mode=LEGACY)
    assert [m.sender for m in default.messages] == [m.sender for m in explicit.messages]
    # Legacy keeps the historical name-based labels (a participant sharing
    # the child's name keeps the plain name — never suffixed).
    assert [m.sender for m in default.messages] == [
        "P7",
        "Noa",
        "P3",
        "P12",
        "Noa",
    ]


async def test_builder_stable_preserves_identities_text_and_flags() -> None:
    messages = pseudonymized_day()
    conversation = await build_conversation(messages, identity_mode=STABLE)
    assert [m.sender for m in conversation.messages] == [
        "P7",
        "Noa",
        "P3",
        "P12",
        "Noa",
    ]
    assert [m.is_monitored_child for m in conversation.messages] == [
        False,
        True,
        False,
        False,
        False,
    ]
    # Message content is preserved exactly — including identifier-like
    # tokens ("P7", "E3") inside text.
    assert [m.text for m in conversation.messages] == [
        "text-m1",
        "ילד המנוטר כותב",
        "text-m3",
        "מי זה P7? וגם E3 שאל",
        "text-m5",
    ]
    # Existing context-window behavior is unchanged: the same pending
    # batch, window bounds and identity verification as legacy.
    legacy = await build_conversation(messages, identity_mode=LEGACY)
    assert conversation.pending_message_ids == legacy.pending_message_ids
    assert conversation.window_start == legacy.window_start
    assert conversation.window_end == legacy.window_end
    assert conversation.identity_verified == legacy.identity_verified
    assert conversation.chat_type == legacy.chat_type


async def test_builder_rejects_invalid_identity_mode() -> None:
    with pytest.raises(ValueError, match="identity mode"):
        SimpleGuardConversationBuilder(
            InMemoryMessageRepository(), identity_mode="anon"
        )


async def test_builder_stable_unattributed_inbound_keeps_identity_gate() -> None:
    messages = pseudonymized_day() + [
        make_message(
            "u1", direction=MessageDirection.INBOUND, sender_id=None, minutes=5
        )
    ]
    conversation = await build_conversation(messages, identity_mode=STABLE)
    assert not conversation.identity_verified
    assert "attribution" in (conversation.identity_reason or "")


# --------------------------------------------------------------------------
# GuardConversationBuilder (legacy shadow arm)
# --------------------------------------------------------------------------


async def test_shadow_builder_stable_passes_identities_through() -> None:
    repo = await seed(pseudonymized_day())
    stable = await GuardConversationBuilder(repo, identity_mode=STABLE).build(
        child_user_id="child", chat_id="group@g.us"
    )
    legacy = await GuardConversationBuilder(repo, identity_mode=LEGACY).build(
        child_user_id="child", chat_id="group@g.us"
    )
    assert [m.sender for m in stable.input.messages] == [
        "P7",
        "child",
        "P3",
        "P12",
        "Noa",
    ]
    # Legacy roles are sorted-sender-id aliases (this builder predates the
    # natural-names contract and never used display names).
    assert [m.sender for m in legacy.input.messages] == [
        "other",
        "child",
        "other_2",
        "other_3",
        "other_4",
    ]


# --------------------------------------------------------------------------
# build_universal_input — serialization boundary
# --------------------------------------------------------------------------


def simple_conversation(
    messages: list[SimpleConversationMessage],
    *,
    pending: list[str],
    chat_type: str = "group",
    child_name: str = "Noa",
) -> SimpleConversation:
    return SimpleConversation(
        child_user_id="child",
        child_name=child_name,
        chat_id="group@g.us",
        chat_type=chat_type,
        connection_id="connection",
        timezone="Asia/Jerusalem",
        window_start=messages[0].timestamp or NOW,
        window_end=messages[-1].timestamp or NOW,
        monitored_child_role="child",
        chat_name="Chat",
        messages=tuple(messages),
        pending_message_ids=tuple(pending),
    )


def smsg(
    message_id: str,
    sender: str,
    *,
    text: str | None = None,
    is_child: bool = False,
    minutes: int = 0,
) -> SimpleConversationMessage:
    return SimpleConversationMessage(
        id=message_id,
        sender=sender,
        text=text if text is not None else f"text-{message_id}",
        is_monitored_child=is_child,
        timestamp=NOW + timedelta(minutes=minutes),
    )


def stable_window() -> list[SimpleConversationMessage]:
    return [
        smsg("m1", "P7", minutes=0),
        smsg("m2", "Noa", is_child=True, minutes=1),
        smsg("m3", "P3", minutes=2),
        smsg("m4", "P12", text="מי זה P7? וגם E3 שאל", minutes=3),
    ]


def test_universal_payload_default_equals_explicit_legacy() -> None:
    messages = stable_window()
    default = build_universal_input(simple_conversation(messages, pending=["m4"]))
    explicit = build_universal_input(
        simple_conversation(messages, pending=["m4"]), identity_mode=LEGACY
    )
    assert default.serialized == explicit.serialized
    payload = json.loads(default.serialized)
    senders = [m["sender"] for m in payload["previous_messages"]] + [
        m["sender"] for m in payload["latest_messages"]
    ]
    # Legacy renumbers by first appearance: P7→P1, P3→P2, P12→P3.
    assert senders == ["P1", "Noa (monitored child)", "P2", "P3"]


def test_universal_payload_stable_keeps_senders_verbatim() -> None:
    messages = stable_window()
    result = build_universal_input(
        simple_conversation(messages, pending=["m4"]), identity_mode=STABLE
    )
    payload = json.loads(result.serialized)
    senders = [m["sender"] for m in payload["previous_messages"]] + [
        m["sender"] for m in payload["latest_messages"]
    ]
    # Non-sequential ids survive: P7 stays P7 although P1-P6 are absent.
    assert senders == ["P7", "Noa (monitored child)", "P3", "P12"]


def test_universal_payload_stable_preserves_evidence_ids_and_text() -> None:
    messages = stable_window()
    result = build_universal_input(
        simple_conversation(messages, pending=["m4"]), identity_mode=STABLE
    )
    payload = json.loads(result.serialized)
    # Evidence ids stay the request-local deterministic M1..Mn contract.
    ids = [m["id"] for m in payload["previous_messages"]] + [
        m["id"] for m in payload["latest_messages"]
    ]
    assert ids == ["M1", "M2", "M3", "M4"]
    assert result.short_to_id == {"M1": "m1", "M2": "m2", "M3": "m3", "M4": "m4"}
    # Message text — including embedded P/E identifier tokens — unchanged.
    assert payload["latest_messages"][0]["text"] == "מי זה P7? וגם E3 שאל"


def test_universal_payload_stable_identical_senders_stay_identical() -> None:
    messages = [
        smsg("m1", "P7", minutes=0),
        smsg("m2", "P7", minutes=1),
    ]
    result = build_universal_input(
        simple_conversation(messages, pending=["m2"]), identity_mode=STABLE
    )
    payload = json.loads(result.serialized)
    senders = [m["sender"] for m in payload["previous_messages"]] + [
        m["sender"] for m in payload["latest_messages"]
    ]
    assert senders == ["P7", "P7"]


def test_universal_payload_stable_child_marker_preserved() -> None:
    messages = [
        smsg("m1", "Noa", is_child=True, minutes=0),
        smsg("m2", "P7", minutes=1),
    ]
    result = build_universal_input(
        simple_conversation(messages, pending=["m2"]), identity_mode=STABLE
    )
    payload = json.loads(result.serialized)
    assert payload["previous_messages"][0]["sender"] == "Noa (monitored child)"
    assert payload["latest_messages"][0]["sender"] == "P7"


def test_universal_payload_stable_overlapping_windows() -> None:
    # Two overlapping window geometries over the same day: the previous
    # section of the second build is the latest section of the first.
    messages = stable_window() + [smsg("m5", "P7", minutes=4)]
    first = build_universal_input(
        simple_conversation(messages[:4], pending=["m4"]), identity_mode=STABLE
    )
    second = build_universal_input(
        simple_conversation(messages, pending=["m5"]), identity_mode=STABLE
    )
    first_payload = json.loads(first.serialized)
    second_payload = json.loads(second.serialized)
    first_all = first_payload["previous_messages"] + first_payload["latest_messages"]
    second_all = second_payload["previous_messages"] + second_payload["latest_messages"]
    by_text = {m["text"]: m["sender"] for m in first_all}
    for message in second_all:
        if message["text"] in by_text:
            assert by_text[message["text"]] == message["sender"]


def test_universal_payload_stable_participant_disappearing_and_returning() -> None:
    full = stable_window()
    without_p3 = [m for m in full if m.sender != "P3"]
    full_result = build_universal_input(
        simple_conversation(full, pending=["m4"]), identity_mode=STABLE
    )
    short_result = build_universal_input(
        simple_conversation(without_p3, pending=["m4"]), identity_mode=STABLE
    )
    full_payload = json.loads(full_result.serialized)
    short_payload = json.loads(short_result.serialized)
    full_senders = {
        m["text"]: m["sender"]
        for m in full_payload["previous_messages"] + full_payload["latest_messages"]
    }
    short_senders = {
        m["text"]: m["sender"]
        for m in short_payload["previous_messages"] + short_payload["latest_messages"]
    }
    for text, sender in short_senders.items():
        assert full_senders[text] == sender
    # P7 does not slide down to P1 when P3 leaves the window.
    assert short_senders["text-m1"] == "P7"


def test_universal_payload_stable_rejects_invalid_mode() -> None:
    with pytest.raises(ValueError, match="identity mode"):
        build_universal_input(
            simple_conversation(stable_window(), pending=["m4"]),
            identity_mode="stable",
        )


# --------------------------------------------------------------------------
# End-to-end: persisted pseudonymized messages → processor → assessments
# --------------------------------------------------------------------------


class StubUniversalAnalyzer:
    analyzer_version = "2026-12-23.1"

    def __init__(self) -> None:
        self.calls: list[Any] = []

    async def analyze_with_raw(self, universal_input) -> Any:
        from echo_v2.services.guard_universal_analyzer import (
            UniversalAnalysisRun,
            UniversalGuardOutput,
            universal_guard_prompt_for,
        )

        self.calls.append(universal_input)
        output = UniversalGuardOutput.model_validate(
            {
                "parent_should_know": True,
                "reason": "reason",
                "evidence_message_ids": ["M4"],
                "parent_message": "הודעה להורים.",
                "notification_type": "security",
            }
        )
        prompt, prompt_version = universal_guard_prompt_for(universal_input.chat_type)
        return UniversalAnalysisRun(
            output=output,
            model="gpt-6-luna",
            raw_response="{}",
            prompt=prompt,
            prompt_version=prompt_version,
        )


class FakeTimezoneResolver:
    async def get_timezone(self, child_user_id: str) -> str | None:
        return "Asia/Jerusalem"


async def test_end_to_end_stable_mode_zero_identity_or_text_transformations() -> None:
    """Regression: the whole analysis boundary preserves identities verbatim.

    From the persisted (Phase-2-pseudonymized) messages through the
    conversation builder, the Universal model input, the analyzer call
    and the adapted assessments, no participant identity and no message
    text is generated, replaced, normalized or renumbered. The judge
    snapshots and the Incident Tracker consume exactly these bytes and
    the assessment rows (matching key child/chat/alert_type, evidence
    UUIDs), so identity consistency across analyzer, judge and incident
    tracker follows from these assertions.
    """
    messages = pseudonymized_day()
    repo = await seed(messages)
    analyzer = StubUniversalAnalyzer()
    processor = GuardUniversalProcessor(
        message_repo=repo,
        analyzer=analyzer,
        timezone_resolver=FakeTimezoneResolver(),
        identity_mode=STABLE,
    )
    prepared = await processor.process_with_context(
        child_user_id="child",
        connection_id="connection",
        chat_id="group@g.us",
        child_name="Noa",
    )
    assert prepared is not None

    # The analyzer received the stable identities byte-exactly.
    assert len(analyzer.calls) == 1
    payload = json.loads(analyzer.calls[0].serialized)
    senders = [m["sender"] for m in payload["previous_messages"]] + [
        m["sender"] for m in payload["latest_messages"]
    ]
    assert senders == ["P7", "Noa (monitored child)", "P3", "P12", "Noa"]
    texts = [m["text"] for m in payload["previous_messages"]] + [
        m["text"] for m in payload["latest_messages"]
    ]
    assert texts == [
        "text-m1",
        "ילד המנוטר כותב",
        "text-m3",
        "מי זה P7? וגם E3 שאל",
        "text-m5",
    ]
    # Evidence ids resolve through the unchanged short-id map.
    assert prepared.security_assessment.evidence_message_ids == ("m4",)

    # The assessment records the identity mode for the review
    # reconstruction, and its input hash fingerprints the stable bytes.
    assert (
        prepared.security_assessment.diagnostics["identity_mode"]
        == "stable_pseudonymized"
    )
    assert prepared.security_assessment.input_content_hash == universal_input_hash(
        analyzer.calls[0]
    )
    # Incident-matching inputs are unchanged by the identity mode.
    assert prepared.security_assessment.chat_id == "group@g.us"
    assert prepared.security_assessment.child_user_id == "child"


async def test_end_to_end_legacy_mode_output_unchanged() -> None:
    messages = pseudonymized_day()
    repo = await seed(messages)
    analyzer = StubUniversalAnalyzer()
    processor = GuardUniversalProcessor(
        message_repo=repo,
        analyzer=analyzer,
        timezone_resolver=FakeTimezoneResolver(),
    )
    prepared = await processor.process_with_context(
        child_user_id="child",
        connection_id="connection",
        chat_id="group@g.us",
        child_name="Noa",
    )
    assert prepared is not None
    payload = json.loads(analyzer.calls[0].serialized)
    senders = [m["sender"] for m in payload["previous_messages"]] + [
        m["sender"] for m in payload["latest_messages"]
    ]
    # Default construction keeps the legacy renumbering byte-identically.
    assert senders == ["P1", "Noa (monitored child)", "P2", "P3", "P4"]
    assert prepared.security_assessment.diagnostics["identity_mode"] == "legacy"


# --------------------------------------------------------------------------
# Feedback-review reconstruction — the mode travels with the assessment
# --------------------------------------------------------------------------


def assessment_with_diagnostics(
    conversation: SimpleConversation,
    *,
    identity_mode: str | None,
    input_hash: str,
) -> SafetyAssessment:
    diagnostics: dict[str, Any] = {
        "analysis_mode": "universal",
        "previous_message_ids": ["m1", "m2", "m3"],
        "latest_message_ids": ["m4"],
    }
    if identity_mode is not None:
        diagnostics["identity_mode"] = identity_mode
    return SafetyAssessment(
        parent_should_know=True,
        child_role=ChildRole.UNKNOWN,
        summary="s",
        evidence_message_ids=("m4",),
        reason="r",
        input_message_ids=("m1", "m2", "m3", "m4"),
        input_content_hash=input_hash,
        child_user_id="child",
        child_name="Noa",
        connection_id="connection",
        chat_id="group@g.us",
        chat_type="group",
        chat_name="Chat",
        timezone="Asia/Jerusalem",
        window_start=NOW,
        window_end=NOW + timedelta(minutes=3),
        model="gpt-6-luna",
        prompt_version="universal-intent-general-he-v2",
        analyzer_version="2026-12-23.1",
        diagnostics=diagnostics,
    )


def test_reconstruction_uses_stable_mode_from_diagnostics() -> None:
    messages = stable_window()
    conversation = simple_conversation(messages, pending=["m4"])
    stable_original = build_universal_input(conversation, identity_mode=STABLE)
    assessment = assessment_with_diagnostics(
        conversation,
        identity_mode="stable_pseudonymized",
        input_hash=universal_input_hash(stable_original),
    )
    rebuilt = _reconstruct_universal_input(conversation, assessment)
    assert rebuilt is not None
    # Byte-identical: the stable identities (and hash) survive the
    # review-reconstruction boundary.
    assert rebuilt.serialized == stable_original.serialized
    assert universal_input_hash(rebuilt) == assessment.input_content_hash


def test_reconstruction_defaults_to_legacy_without_diagnostics() -> None:
    messages = stable_window()
    conversation = simple_conversation(messages, pending=["m4"])
    legacy_original = build_universal_input(conversation, identity_mode=LEGACY)
    assessment = assessment_with_diagnostics(
        conversation,
        identity_mode=None,
        input_hash=universal_input_hash(legacy_original),
    )
    rebuilt = _reconstruct_universal_input(conversation, assessment)
    assert rebuilt is not None
    assert rebuilt.serialized == legacy_original.serialized


def test_reconstruction_ignores_unknown_recorded_mode() -> None:
    messages = stable_window()
    conversation = simple_conversation(messages, pending=["m4"])
    legacy_original = build_universal_input(conversation, identity_mode=LEGACY)
    assessment = assessment_with_diagnostics(
        conversation,
        identity_mode="not-a-mode",
        input_hash=universal_input_hash(legacy_original),
    )
    rebuilt = _reconstruct_universal_input(conversation, assessment)
    assert rebuilt is not None
    assert rebuilt.serialized == legacy_original.serialized


def test_universal_review_snapshot_keeps_stable_senders_sanitized() -> None:
    """The universal-format review payload keeps the stable P ids.

    ``sanitize_conversation_snapshot`` replaces only the monitored-child
    sender (privacy control) in the Universal format; the other senders
    are the already-pseudonymous contract ids and pass through — so the
    reviewer sees the same stable identities the analyzer saw.
    """
    messages = stable_window()
    stable_original = build_universal_input(
        simple_conversation(messages, pending=["m4"]), identity_mode=STABLE
    )
    snapshot = json.loads(stable_original.serialized)
    sanitized = sanitize_conversation_snapshot(snapshot)
    senders = [m["sender"] for m in sanitized["previous_messages"]] + [
        m["sender"] for m in sanitized["latest_messages"]
    ]
    assert senders == ["P7", "child", "P3", "P12"]
    assert sanitized["context"]["monitored_child_name"] == "monitored-child"
