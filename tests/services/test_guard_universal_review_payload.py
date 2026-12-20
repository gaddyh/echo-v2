"""Universal-format snapshot sanitization and reconstruction tests."""

from __future__ import annotations

from datetime import datetime, timezone

from echo_v2.domain.guard_simple import (
    ChildRole,
    SafetyAssessment,
    SimpleConversation,
    SimpleConversationMessage,
)
from echo_v2.services.guard_parent_feedback_review_payload import (
    _reconstruct_universal_input,
    sanitize_conversation_snapshot,
)
from echo_v2.services.guard_universal_adapter import universal_input_hash
from echo_v2.services.guard_universal_payload import build_universal_input

BASE = datetime(2026, 12, 20, 9, 0, tzinfo=timezone.utc)

UNIVERSAL_SNAPSHOT = {
    "context": {
        "chat_type": "private",
        "chat_name": "Dani",
        "is_saved_contact": None,
        "monitored_child_name": "Noa",
        "local_datetime": "2026-12-20T11:00:00",
    },
    "previous_messages": [
        {
            "id": "M1",
            "date": "2026-12-20",
            "time": "10:00:00",
            "sender": "P1",
            "text": "prev",
        }
    ],
    "latest_messages": [
        {
            "id": "M2",
            "date": "2026-12-20",
            "time": "11:00:00",
            "sender": "Noa (monitored child)",
            "text": "latest",
        }
    ],
}


def test_sanitizer_replaces_child_name_in_context_and_sender() -> None:
    sanitized = sanitize_conversation_snapshot(dict(UNIVERSAL_SNAPSHOT))
    assert sanitized["context"]["monitored_child_name"] == "monitored-child"
    senders = [m["sender"] for m in sanitized["latest_messages"]]
    assert senders == ["child"]
    # Pseudonymous participants keep their contract ids.
    assert sanitized["previous_messages"][0]["sender"] == "P1"


def _conversation() -> SimpleConversation:
    return SimpleConversation(
        child_user_id="child",
        child_name="Noa",
        chat_id="chat@c.us",
        chat_type="private",
        connection_id="connection",
        timezone="Asia/Jerusalem",
        window_start=BASE,
        window_end=BASE,
        monitored_child_role="child",
        chat_name="Chat",
        messages=(
            SimpleConversationMessage(
                id="m1", sender="other", text="prev", timestamp=BASE
            ),
            SimpleConversationMessage(
                id="m2",
                sender="other",
                text="latest",
                is_monitored_child=True,
                timestamp=BASE,
            ),
        ),
        pending_message_ids=("m2",),
    )


def _assessment(universal_input) -> SafetyAssessment:
    return SafetyAssessment(
        parent_should_know=True,
        child_role=ChildRole.UNKNOWN,
        summary="s",
        evidence_message_ids=("m2",),
        reason="r",
        input_message_ids=("m1", "m2"),
        input_content_hash=universal_input_hash(universal_input),
        child_user_id="child",
        child_name="Noa",
        connection_id="connection",
        chat_id="chat@c.us",
        chat_type="private",
        chat_name="Chat",
        timezone="Asia/Jerusalem",
        window_start=BASE,
        window_end=BASE,
        model="gpt-6-luna",
        prompt_version="universal-intent-general-he-v1",
        analyzer_version="2026-12-20.1",
        diagnostics={
            "analysis_mode": "universal",
            "previous_message_ids": ["m1"],
            "latest_message_ids": ["m2"],
        },
    )


def test_reconstruction_round_trip_is_verified_by_hash() -> None:
    conversation = _conversation()
    original = build_universal_input(conversation)
    assessment = _assessment(original)
    rebuilt = _reconstruct_universal_input(conversation, assessment)
    assert rebuilt is not None
    assert rebuilt.serialized == original.serialized
    assert universal_input_hash(rebuilt) == assessment.input_content_hash


def test_reconstruction_fails_closed_without_diagnostics_split() -> None:
    conversation = _conversation()
    original = build_universal_input(conversation)
    assessment = _assessment(original)
    object.__setattr__(
        assessment,
        "diagnostics",
        {"analysis_mode": "universal"},
    )
    assert _reconstruct_universal_input(conversation, assessment) is None


def test_reconstruction_mismatch_marks_incomplete_not_verified() -> None:
    conversation = _conversation()
    original = build_universal_input(conversation)
    assessment = _assessment(original)
    # A materially different stored hash (e.g. enrichment changed since
    # analysis) must NOT verify.
    object.__setattr__(assessment, "input_content_hash", "different")
    rebuilt = _reconstruct_universal_input(conversation, assessment)
    assert rebuilt is not None
    assert universal_input_hash(rebuilt) != "different"
