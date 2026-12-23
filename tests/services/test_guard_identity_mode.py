"""GUARD_IDENTITY_MODE — participant-identity passthrough (Phase 1) tests.

Covers the ``GUARD_IDENTITY_MODE`` configuration flag: ``legacy`` (the
default) must keep every existing participant-label derivation
byte-identically, while ``stable_pseudonymized`` must pass incoming
identities through the pipeline verbatim — validated against the P
identifier contract, never renumbered, with no raw phone numbers, JIDs or
LIDs leaking into model inputs, errors, review payloads, candidate
exports or Gold cases — while preserving message text,
monitored-child identification, evidence ids and the existing
window/analyzer behavior.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from echo_v2.domain.chat import Message
from echo_v2.domain.guard_parent_feedback import (
    GuardFeedbackRating,
    GuardParentFeedback,
)
from echo_v2.domain.guard_simple import (
    ChildRole,
    SafetyAssessment,
    SimpleConversation,
    SimpleConversationMessage,
)
from echo_v2.evals.feedback_candidates import (
    ResolvedGroundTruth,
    cognitive_situation_snapshot,
)
from echo_v2.persistence.chat_repositories import InMemoryMessageRepository
from echo_v2.persistence.guard_simple_repositories import (
    GuardProcessingIntegrityError,
)
from echo_v2.ports.whatsapp import MessageDirection
from echo_v2.services.guard_conversation import (
    GUARD_IDENTITY_MODES,
    IDENTITY_MODE_LEGACY,
    IDENTITY_MODE_STABLE_PSEUDONYMIZED,
    GuardConversationBuilder,
    SimpleGuardConversationBuilder,
    resolve_sender_labels,
)
from echo_v2.services.guard_incident_review_service import (
    GuardIncidentReviewService,
    _assessment_identity_mode,
)
from echo_v2.services.guard_parent_feedback_review_payload import (
    RecoveredReviewContext,
    ReviewNotificationView,
    build_review_run_payload,
    sanitize_conversation_snapshot,
)
from echo_v2.services.guard_regression_candidates import (
    GuardRegressionCandidatesService,
    _Derived,
)
from echo_v2.services.guard_universal_adapter import universal_input_hash
from echo_v2.services.guard_universal_payload import build_universal_input
from echo_v2.services.guard_universal_processor import GuardUniversalProcessor

NOW = datetime(2026, 12, 22, 10, tzinfo=timezone.utc)
STABLE = IDENTITY_MODE_STABLE_PSEUDONYMIZED
LEGACY = IDENTITY_MODE_LEGACY

# Raw identity shapes that must NEVER reach a model input, an error
# message, a review payload or an export in stable mode.
RAW_IDENTITIES = [
    "972501234567",  # raw phone number
    "972501234567@s.whatsapp.net",  # raw JID
    "9876543210@lid",  # raw LID
    "Dana",  # plain display name (not a pseudonym)
    "P07",  # leading zero violates the P contract
    "p7",  # lowercase violates the P contract
    "P7x",  # trailing garbage
    "P 7",  # inner whitespace
    "monitored_child",  # reserved child marker
]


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

    Every inbound sender carries a stable P-format pseudonym in
    ``sender_name`` (with opaque technical ids in ``sender_id``); message
    text references other pseudonyms to pin sender/text consistency.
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
            text="P7: I spoke with P19 about E3",
        ),
        make_message(
            "m5",
            direction=MessageDirection.INBOUND,
            sender_id="opaque-d",
            sender_name="P19",
            minutes=4,
        ),
    ]


def display_name_day() -> list[Message]:
    """A legacy-mode day with real display names (incl. a participant
    sharing the monitored child's configured name)."""
    return [
        make_message(
            "m1",
            direction=MessageDirection.INBOUND,
            sender_id="opaque-a",
            sender_name="Dana",
            minutes=0,
        ),
        make_message(
            "m2",
            direction=MessageDirection.OUTBOUND,
            sender_id=None,
            minutes=1,
        ),
        make_message(
            "m3",
            direction=MessageDirection.INBOUND,
            sender_id="opaque-b",
            sender_name="Noa",
            minutes=2,
        ),
        make_message(
            "m4",
            direction=MessageDirection.INBOUND,
            sender_id="opaque-c",
            minutes=3,
        ),
        make_message(
            "m5",
            direction=MessageDirection.INBOUND,
            sender_id=None,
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
# resolve_sender_labels — legacy unchanged, stable passthrough + validation
# --------------------------------------------------------------------------


def test_resolve_labels_default_equals_explicit_legacy() -> None:
    messages = display_name_day() + [
        make_message(
            "m6",
            direction=MessageDirection.INBOUND,
            sender_id="opaque-e",
            sender_name="Dana",
            minutes=5,
        )
    ]
    assert resolve_sender_labels(messages, "Noa") == resolve_sender_labels(
        messages, "Noa", identity_mode=LEGACY
    )
    # The legacy derivations are still exactly the historical ones:
    # display names, the sorted-sender-id alias fallback for the unnamed
    # participant, the numbered unknown marker for the unattributed
    # message, and the append-stable disambiguation suffix.
    labels = resolve_sender_labels(messages, "Noa")
    assert [label for label, _ in labels] == [
        "Dana",
        "Noa",
        "Noa",
        "other_3",
        "unknown_participant_1",
        "Dana (2)",
    ]


def test_resolve_labels_stable_passes_incoming_identities_verbatim() -> None:
    messages = pseudonymized_day()
    labels = resolve_sender_labels(messages, "Noa", identity_mode=STABLE)
    assert [label for label, _ in labels] == ["P7", "Noa", "P3", "P12", "P19"]
    # Non-sequential identifiers are never renumbered: P7 stays P7 even
    # though P1-P6 never appear in this window.
    assert "P1" not in {label for label, _ in labels}


def test_resolve_labels_stable_keeps_child_flag_and_label() -> None:
    labels = resolve_sender_labels(pseudonymized_day(), "Noa", identity_mode=STABLE)
    flags = [flag for _, flag in labels]
    assert flags == [False, True, False, False, False]
    # The outbound message keeps the configured child label; the
    # direction-derived flag — never the name — identifies the child.
    assert labels[1] == ("Noa", True)


def test_resolve_labels_stable_identical_pseudonyms_stay_identical() -> None:
    messages = [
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
            sender_name="P7",
            minutes=1,
        ),
    ]
    labels = resolve_sender_labels(messages, "Noa", identity_mode=STABLE)
    assert [label for label, _ in labels] == ["P7", "P7"]
    # Legacy disambiguates with a suffix; stable passes both through.
    legacy = resolve_sender_labels(messages, "Noa")
    assert [label for label, _ in legacy] == ["P7", "P7 (2)"]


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
    without_p3 = [m for m in day if m.sender_id != "opaque-b"]
    short_labels = resolve_sender_labels(without_p3, "Noa", identity_mode=STABLE)
    full_labels = resolve_sender_labels(day, "Noa", identity_mode=STABLE)
    assert [label for label, _ in short_labels if label == "P3"] == []
    by_id_short = {m.id: label for m, (label, _) in zip(without_p3, short_labels)}
    by_id_full = {m.id: label for m, (label, _) in zip(day, full_labels)}
    for message_id, label in by_id_short.items():
        assert by_id_full[message_id] == label


@pytest.mark.parametrize("raw_identity", RAW_IDENTITIES)
def test_resolve_labels_stable_rejects_raw_and_invalid_identities(
    raw_identity: str,
) -> None:
    messages = [
        make_message(
            "m1",
            direction=MessageDirection.INBOUND,
            sender_id="opaque-a",
            sender_name=raw_identity,
        )
    ]
    with pytest.raises(GuardProcessingIntegrityError):
        resolve_sender_labels(messages, "Noa", identity_mode=STABLE)


def test_resolve_labels_stable_rejects_missing_identity() -> None:
    messages = [
        make_message(
            "m1",
            direction=MessageDirection.INBOUND,
            sender_id="opaque-a",
            sender_name=None,
        )
    ]
    with pytest.raises(GuardProcessingIntegrityError):
        resolve_sender_labels(messages, "Noa", identity_mode=STABLE)


@pytest.mark.parametrize(
    "raw_identity", ["972501234567", "972501234567@s.whatsapp.net", "9876543210@lid"]
)
def test_resolve_labels_stable_error_carries_no_raw_identity(
    raw_identity: str,
) -> None:
    messages = [
        make_message(
            "m1",
            direction=MessageDirection.INBOUND,
            sender_id="opaque-a",
            sender_name=raw_identity,
        )
    ]
    with pytest.raises(GuardProcessingIntegrityError) as excinfo:
        resolve_sender_labels(messages, "Noa", identity_mode=STABLE)
    # The failure never leaks the raw identity through the exception
    # (which the worker logs) — only the opaque message id and reason.
    assert raw_identity not in str(excinfo.value)


def test_resolve_labels_rejects_invalid_mode() -> None:
    with pytest.raises(ValueError, match="identity mode"):
        resolve_sender_labels([], "Noa", identity_mode="pseudonymized")


# --------------------------------------------------------------------------
# SimpleGuardConversationBuilder — window construction + text preservation
# --------------------------------------------------------------------------


async def test_builder_default_equals_explicit_legacy() -> None:
    messages = display_name_day()
    default = await build_conversation(messages)
    explicit = await build_conversation(messages, identity_mode=LEGACY)
    assert [m.sender for m in default.messages] == [m.sender for m in explicit.messages]
    # Legacy keeps the historical name-based labels: the sorted-id alias
    # fallback, the numbered unknown marker, and the plain child name for
    # a participant sharing it (never suffixed).
    assert [m.sender for m in default.messages] == [
        "Dana",
        "Noa",
        "Noa",
        "other_3",
        "unknown_participant_1",
    ]


async def test_builder_stable_preserves_identities_text_and_flags() -> None:
    messages = pseudonymized_day()
    conversation = await build_conversation(messages, identity_mode=STABLE)
    assert [m.sender for m in conversation.messages] == [
        "P7",
        "Noa",
        "P3",
        "P12",
        "P19",
    ]
    assert [m.is_monitored_child for m in conversation.messages] == [
        False,
        True,
        False,
        False,
        False,
    ]
    # Message content is preserved exactly — including identifier-like
    # tokens ("P7", "P19", "E3") inside text.
    assert [m.text for m in conversation.messages] == [
        "text-m1",
        "ילד המנוטר כותב",
        "text-m3",
        "P7: I spoke with P19 about E3",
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


async def test_builder_stable_rejects_raw_identities_before_analysis() -> None:
    messages = [
        make_message(
            "m1",
            direction=MessageDirection.INBOUND,
            sender_id="opaque-a",
            sender_name="972501234567@s.whatsapp.net",
        )
    ]
    with pytest.raises(GuardProcessingIntegrityError):
        await build_conversation(messages, identity_mode=STABLE)


async def test_builder_stable_rejects_unattributed_inbound() -> None:
    messages = pseudonymized_day() + [
        make_message(
            "u1", direction=MessageDirection.INBOUND, sender_id=None, minutes=5
        )
    ]
    # Unattributed inbound = missing participant identity: the existing
    # processing-integrity failure, never a generated identifier.
    with pytest.raises(GuardProcessingIntegrityError):
        await build_conversation(messages, identity_mode=STABLE)
    # Legacy keeps the operational-null identity gate for the same data.
    legacy = await build_conversation(messages, identity_mode=LEGACY)
    assert not legacy.identity_verified
    assert "attribution" in (legacy.identity_reason or "")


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
        "P19",
    ]
    # Legacy roles are sorted-sender-id aliases (this builder predates
    # the natural-names contract and never used display names).
    assert [m.sender for m in legacy.input.messages] == [
        "other",
        "child",
        "other_2",
        "other_3",
        "other_4",
    ]


async def test_shadow_builder_stable_rejects_raw_identities() -> None:
    repo = await seed(
        [
            make_message(
                "m1",
                direction=MessageDirection.INBOUND,
                sender_id="opaque-a",
                sender_name="972501234567",
            )
        ]
    )
    with pytest.raises(GuardProcessingIntegrityError):
        await GuardConversationBuilder(repo, identity_mode=STABLE).build(
            child_user_id="child", chat_id="group@g.us"
        )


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
        smsg("m4", "P12", text="P7: I spoke with P19 about E3", minutes=3),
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
    assert payload["latest_messages"][0]["text"] == "P7: I spoke with P19 about E3"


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


@pytest.mark.parametrize("raw_identity", RAW_IDENTITIES)
def test_universal_payload_stable_rejects_non_contract_senders(
    raw_identity: str,
) -> None:
    messages = [
        smsg("m1", "P7", minutes=0),
        smsg("m2", raw_identity, minutes=1),
    ]
    with pytest.raises(GuardProcessingIntegrityError) as excinfo:
        build_universal_input(
            simple_conversation(messages, pending=["m2"]), identity_mode=STABLE
        )
    assert raw_identity not in str(excinfo.value)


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


async def make_processor(
    messages: list[Message], *, analyzer: StubUniversalAnalyzer, identity_mode: str
) -> GuardUniversalProcessor:
    repo = InMemoryMessageRepository()
    for item in messages:
        await repo.save(item)
    return GuardUniversalProcessor(
        message_repo=repo,
        analyzer=analyzer,
        timezone_resolver=FakeTimezoneResolver(),
        identity_mode=identity_mode,
    )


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
    analyzer = StubUniversalAnalyzer()
    processor = await make_processor(
        pseudonymized_day(), analyzer=analyzer, identity_mode=STABLE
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
    assert senders == ["P7", "Noa (monitored child)", "P3", "P12", "P19"]
    texts = [m["text"] for m in payload["previous_messages"]] + [
        m["text"] for m in payload["latest_messages"]
    ]
    assert texts == [
        "text-m1",
        "ילד המנוטר כותב",
        "text-m3",
        "P7: I spoke with P19 about E3",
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
    analyzer = StubUniversalAnalyzer()
    processor = await make_processor(
        pseudonymized_day(), analyzer=analyzer, identity_mode=LEGACY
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


@pytest.mark.parametrize(
    "raw_identity", ["972501234567", "972501234567@s.whatsapp.net", "9876543210@lid"]
)
async def test_end_to_end_stable_mode_rejects_raw_identities_before_ai(
    raw_identity: str,
) -> None:
    """No AI invocation when identity validation fails.

    The batch fails through the existing processing-integrity
    mechanism: the analyzer is never called, nothing is persisted, and
    the error carries no raw identity value.
    """
    messages = pseudonymized_day()[:1] + [
        make_message(
            "m2",
            direction=MessageDirection.INBOUND,
            sender_id="opaque-z",
            sender_name=raw_identity,
            minutes=1,
        )
    ]
    analyzer = StubUniversalAnalyzer()
    processor = await make_processor(messages, analyzer=analyzer, identity_mode=STABLE)
    with pytest.raises(GuardProcessingIntegrityError) as excinfo:
        await processor.process_with_context(
            child_user_id="child",
            connection_id="connection",
            chat_id="group@g.us",
            child_name="Noa",
        )
    assert analyzer.calls == []
    assert raw_identity not in str(excinfo.value)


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
    from echo_v2.services.guard_parent_feedback_review_payload import (
        _reconstruct_universal_input,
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
    from echo_v2.services.guard_parent_feedback_review_payload import (
        _reconstruct_universal_input,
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
    from echo_v2.services.guard_parent_feedback_review_payload import (
        _reconstruct_universal_input,
    )

    rebuilt = _reconstruct_universal_input(conversation, assessment)
    assert rebuilt is not None
    assert rebuilt.serialized == legacy_original.serialized


# --------------------------------------------------------------------------
# Gap 2 — sanitize, review payloads, candidates, Gold exports
# --------------------------------------------------------------------------


def natural_names_snapshot() -> dict[str, Any]:
    """A legacy-format (natural-names) analyzer input whose stable-mode
    senders are upstream pseudonyms referenced inside message text."""
    return {
        "context": {
            "monitored_child": "Noa",
            "chat_type": "group",
            "timezone": "Asia/Jerusalem",
        },
        "messages": [
            {
                "id": "m1",
                "sender": "P7",
                "is_monitored_child": False,
                "text": "I spoke with P19 about E3",
            },
            {
                "id": "m2",
                "sender": "P19",
                "text": "P7 told me too",
            },
            {
                "id": "m3",
                "sender": "Noa",
                "is_monitored_child": True,
                "text": "ילד המנוטר כותב",
            },
        ],
        "window": {"start": "2026-12-22T00:00:00+00:00"},
    }


def test_sanitize_stable_preserves_identities_and_text_references() -> None:
    sanitized = sanitize_conversation_snapshot(
        natural_names_snapshot(), identity_mode=STABLE
    )
    # P7 stays P7 and P19 stays P19 — no independent renumbering that
    # would break the relationship with the references in message text
    # ("P7: I spoke with P19" must NOT become "other_1: I spoke with P19").
    assert [m["sender"] for m in sanitized["messages"]] == ["P7", "P19", "child"]
    assert sanitized["messages"][0]["text"] == "I spoke with P19 about E3"
    # The child-related privacy controls are unchanged: the configured
    # name never survives sanitization.
    assert sanitized["context"]["monitored_child"] == "monitored-child"


def test_sanitize_legacy_renumbering_unchanged() -> None:
    sanitized = sanitize_conversation_snapshot(natural_names_snapshot())
    # Historical behavior: non-child senders renumbered to the
    # child/other_N Gold vocabulary by first appearance.
    assert [m["sender"] for m in sanitized["messages"]] == [
        "other",
        "other_2",
        "child",
    ]
    assert sanitized["context"]["monitored_child"] == "monitored-child"


def test_sanitize_rejects_invalid_mode() -> None:
    with pytest.raises(ValueError, match="identity mode"):
        sanitize_conversation_snapshot({}, identity_mode="stable")


def _review_context(identity_mode: str) -> RecoveredReviewContext:
    return RecoveredReviewContext(
        serialized_input=natural_names_snapshot(),
        completeness="verified",
        provenance="judge_snapshot",
        analyzer_output={
            "parent_should_know": True,
            "child_role": "unknown",
            "summary": "סיכום",
            "reason": "reason",
            "evidence_message_ids": ["m1"],
        },
        analyzer_model="gpt-6-luna",
        analyzer_prompt_version="baseline-b-v9-categories",
        analyzer_version="2026-12-14.1",
        evidence_message_ids=("m1",),
        assessment_created_at=NOW,
        assessment_id="assessment-1",
        identity_mode=identity_mode,
    )


def _notification() -> ReviewNotificationView:
    return ReviewNotificationView(
        template_name="guard_security_alert_he",
        language="he",
        selected_template="guard_security_alert_he",
        body_params=("Noa", "סיכום"),
        sent_at=NOW,
    )


def _feedback() -> GuardParentFeedback:
    return GuardParentFeedback(
        notification_action_id="action-1",
        guardian_user_id="guardian-001",
        child_user_id="child-001",
        guard_type="security",
        assessment_id="assessment-1",
        rating=GuardFeedbackRating.NOT_HELPFUL,
        inbound_message_id="inbound-1",
        provider_timestamp=NOW,
        thank_you_scheduled=False,
        created_at=NOW,
        updated_at=NOW,
    )


def test_review_run_payload_preserves_stable_identities() -> None:
    payload = build_review_run_payload(
        context=_review_context(STABLE),
        guard_type="security",
        notification=_notification(),
        feedback=_feedback(),
        triggering_rating="not_helpful",
        job_created_at=NOW,
    )
    snapshot = payload["inputs"]["conversation_snapshot"]
    assert [m["sender"] for m in snapshot["messages"]] == ["P7", "P19", "child"]
    assert snapshot["context"]["monitored_child"] == "monitored-child"


def test_review_run_payload_legacy_renumbering_unchanged() -> None:
    payload = build_review_run_payload(
        context=_review_context(LEGACY),
        guard_type="security",
        notification=_notification(),
        feedback=_feedback(),
        triggering_rating="not_helpful",
        job_created_at=NOW,
    )
    snapshot = payload["inputs"]["conversation_snapshot"]
    assert [m["sender"] for m in snapshot["messages"]] == [
        "other",
        "other_2",
        "child",
    ]


def cognitive_situation_input() -> dict[str, Any]:
    return {
        "conversation": {
            "previous_messages": [
                {"id": "M1", "sender": "P7", "text": "prev"},
            ],
            "latest_messages": [
                {"id": "M2", "sender": "Noa (monitored child)", "text": "latest"},
                {"id": "M3", "sender": "P19", "text": "P7 wrote me"},
            ],
        },
        "situation": {"id": "S1", "description": "d"},
        "mapped_latest_ids": ["M2", "M3"],
    }


def test_cognitive_situation_snapshot_stable_preserves_identities() -> None:
    snapshot = cognitive_situation_snapshot(
        cognitive_situation_input(), "group", identity_mode=STABLE
    )
    assert [m["sender"] for m in snapshot["messages"]] == ["P7", "child", "P19"]
    assert snapshot["messages"][2]["text"] == "P7 wrote me"


def test_cognitive_situation_snapshot_legacy_renumbering_unchanged() -> None:
    snapshot = cognitive_situation_snapshot(cognitive_situation_input(), "group")
    assert [m["sender"] for m in snapshot["messages"]] == ["other", "child", "other_2"]


def _candidate_service() -> GuardRegressionCandidatesService:
    return GuardRegressionCandidatesService(session_factory=None)


def _representative_row(identity_mode: str | None) -> dict[str, Any]:
    row: dict[str, Any] = {
        "sample_id": "sample-1",
        "evaluation_id": "11111111-1111-1111-1111-111111111111",
        "assessment_id": "21111111-1111-1111-1111-111111111111",
        "guard_type": "security",
        "human_label": "false",
        "frame_analyzer_decision": True,
        "frame_judge_decision": True,
        "reviewer_user_id": "31111111-1111-1111-1111-111111111111",
        "reviewed_at": NOW,
        "child_user_id": "41111111-1111-1111-1111-111111111111",
        "judge_result": {"verdict": "correct"},
        "serialized_input": json.dumps(natural_names_snapshot()),
        "auxiliary_labels": None,
    }
    if identity_mode is not None:
        row["identity_mode"] = identity_mode
    return row


def test_representative_candidate_preserves_stable_identities() -> None:
    service = _candidate_service()
    derived = service._derive_representative_one(_representative_row(STABLE))
    assert [m["sender"] for m in derived.snapshot["messages"]] == [
        "P7",
        "P19",
        "child",
    ]


def test_representative_candidate_legacy_renumbering_unchanged() -> None:
    service = _candidate_service()
    derived = service._derive_representative_one(_representative_row(None))
    assert [m["sender"] for m in derived.snapshot["messages"]] == [
        "other",
        "other_2",
        "child",
    ]


def test_investigation_candidate_preserves_stable_identities() -> None:
    service = _candidate_service()
    row = _representative_row(STABLE)
    row.update(
        {
            "evaluation_id": "51111111-1111-1111-1111-111111111111",
            "human_verdict": "analyzer_correct",
            "review_event_id": "61111111-1111-1111-1111-111111111111",
            "analyzer_output": {"parent_should_know": True},
            "ground_truth": None,
        }
    )
    derived = service._derive_one(row)
    assert [m["sender"] for m in derived.snapshot["messages"]] == [
        "P7",
        "P19",
        "child",
    ]


def test_stable_candidate_fragment_is_canonical_gold_valid() -> None:
    """The Gold export schema accepts stable identifiers.

    The canonical message schema carries free-form senders (only the
    ``child`` label is reserved), so a stable-mode candidate fragment
    with P identifiers passes the exact approval-time validation gate
    the exporter applies.
    """
    service = _candidate_service()
    derived = _Derived(
        evaluation_id="71111111-1111-1111-1111-111111111111",
        assessment_id="81111111-1111-1111-1111-111111111111",
        child_user_id="91111111-1111-1111-1111-111111111111",
        guard_type="security",
        fingerprint="a" * 64,
        chat_type="group",
        verdict="analyzer_correct",
        reviewer_user_id="11111111-2222-1111-1111-111111111111",
        reviewed_at=NOW,
        review_event_id="11111111-3333-1111-1111-111111111111",
        ground_truth=ResolvedGroundTruth(decision=True, source="investigation"),
        reason=None,
        analyzer_decision=True,
        judge_decision=None,
        failure_categories=[],
        snapshot=sanitize_conversation_snapshot(
            natural_names_snapshot(), identity_mode=STABLE
        ),
    )
    fragment = service._case_fragment(derived)
    assert fragment is not None
    assert [m["sender"] for m in fragment["messages"]] == ["P7", "P19", "child"]
    assert service._validate_fragment(fragment) is None


# --------------------------------------------------------------------------
# Incident review snapshots — stable sender validation
# --------------------------------------------------------------------------


def _incident_service() -> GuardIncidentReviewService:
    # No identity-mode configuration: reviews reconstruct under the
    # reviewed assessment's own recorded mode, never a global setting.
    return GuardIncidentReviewService(
        session_factory=None,
        overview=None,
        candidates=None,
    )


def test_incident_review_stable_sender_passes_valid_pseudonym_through() -> None:
    service = _incident_service()
    assert service._stable_sender({"id": "m1", "sender_name": "P7"}) == "P7"


@pytest.mark.parametrize(
    "raw_identity", ["972501234567", "972501234567@s.whatsapp.net", "9876543210@lid"]
)
def test_incident_review_stable_sender_rejects_raw_identities(
    raw_identity: str,
) -> None:
    service = _incident_service()
    with pytest.raises(ValueError) as excinfo:
        service._stable_sender({"id": "m1", "sender_name": raw_identity})
    assert raw_identity not in str(excinfo.value)


def test_incident_review_stable_sender_rejects_missing_identity() -> None:
    service = _incident_service()
    with pytest.raises(ValueError):
        service._stable_sender({"id": "m1", "sender_name": None})


# The Phase 1 incident-review regression: P identifier validation
# applies to THIRD-PARTY (inbound) participants only. The monitored
# child's own messages are identified authoritatively by direction
# (outbound) and preserved verbatim in both modes — a stable-mode
# review containing monitored-child messages must succeed, preserve
# the child's identity and never reject the snapshot.


def test_incident_review_stable_snapshot_preserves_monitored_child_messages() -> None:
    service = _incident_service()
    child_row = {
        "id": "m1",
        "direction": "outbound",
        "sender_name": "Noa",
        "sender_id": None,
    }
    # The child's sender is preserved verbatim — not P-validated,
    # not replaced, not refused.
    assert service._snapshot_sender(child_row, STABLE) == "Noa"
    # A child message with NO display name falls back exactly like
    # the legacy snapshot did (sender_id, then "unknown").
    assert (
        service._snapshot_sender(
            {
                "id": "m2",
                "direction": "outbound",
                "sender_name": None,
                "sender_id": None,
            },
            STABLE,
        )
        == "unknown"
    )
    assert (
        service._snapshot_sender(
            {
                "id": "m3",
                "direction": "outbound",
                "sender_name": None,
                "sender_id": "972500111222",
            },
            STABLE,
        )
        == "972500111222"
    )


def test_incident_review_stable_snapshot_validates_third_party_senders() -> None:
    service = _incident_service()
    peer_row = {"id": "m1", "direction": "inbound", "sender_name": "P7"}
    assert service._snapshot_sender(peer_row, STABLE) == "P7"
    with pytest.raises(ValueError) as excinfo:
        service._snapshot_sender(
            {"id": "m2", "direction": "inbound", "sender_name": "Dana"}, STABLE
        )
    assert "Dana" not in str(excinfo.value)


def test_incident_review_legacy_snapshot_unchanged_for_all_directions() -> None:
    service = _incident_service()
    assert (
        service._snapshot_sender(
            {
                "id": "m1",
                "direction": "inbound",
                "sender_name": "Dana",
                "sender_id": "x",
            },
            LEGACY,
        )
        == "Dana"
    )
    assert (
        service._snapshot_sender(
            {
                "id": "m2",
                "direction": "outbound",
                "sender_name": "Dana",
                "sender_id": "x",
            },
            LEGACY,
        )
        == "Dana"
    )


def test_incident_review_assessment_recorded_mode_drives_reconstruction() -> None:
    # Historical rows without a recorded mode and unknown values fail
    # safe to legacy — never the current global configuration.
    assert _assessment_identity_mode({}) == LEGACY
    assert _assessment_identity_mode({"identity_mode": None}) == LEGACY
    assert _assessment_identity_mode({"identity_mode": "tomorrow"}) == LEGACY
    assert _assessment_identity_mode({"identity_mode": "legacy"}) == LEGACY
    assert _assessment_identity_mode({"identity_mode": STABLE}) == STABLE
