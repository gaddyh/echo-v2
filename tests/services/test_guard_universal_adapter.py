"""Compatibility adapter — Universal decision to Echo assessments tests."""

from __future__ import annotations

from datetime import datetime, timezone

from echo_v2.domain.guard_simple import ChildRole, SimpleConversation
from echo_v2.services.guard_universal_adapter import (
    adapt_universal_decision,
    universal_input_hash,
)
from echo_v2.services.guard_universal_analyzer import (
    UNIVERSAL_GUARD_PROMPT_SHA256,
    UNIVERSAL_GUARD_SCHEMA_SHA256,
    UniversalGuardOutput,
)
from echo_v2.services.guard_universal_payload import UniversalInput

BASE = datetime(2026, 12, 20, 9, 0, tzinfo=timezone.utc)
SCHEMA = "0" * 64
PROMPT = "1" * 64


def make_input() -> UniversalInput:
    short_to_id = {"M1": "uuid-prev", "M2": "uuid-latest"}
    return UniversalInput(
        serialized='{"context": {"chat_type": "private"}, "previous_messages": [{"id": "M1"}], "latest_messages": [{"id": "M2"}]}',
        child_user_id="child",
        chat_id="chat@c.us",
        chat_type="private",
        previous_message_ids=("uuid-prev",),
        latest_message_ids=("uuid-latest",),
        short_to_id=short_to_id,
        id_to_short={"uuid-prev": "M1", "uuid-latest": "M2"},
        local_datetime="2026-12-20T12:00:00",
    )


def make_conversation() -> SimpleConversation:
    from echo_v2.domain.guard_simple import SimpleConversationMessage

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
                id="uuid-prev", sender="other", text="prev", timestamp=BASE
            ),
            SimpleConversationMessage(
                id="uuid-latest",
                sender="other",
                text="latest",
                is_monitored_child=True,
                timestamp=BASE,
            ),
        ),
        pending_message_ids=("uuid-latest",),
    )


def adapt(output: UniversalGuardOutput):
    return adapt_universal_decision(
        output=output,
        conversation=make_conversation(),
        universal_input=make_input(),
        model="gpt-6-luna",
        prompt_version="universal-intent-general-he-v2",
        analyzer_version="2026-12-20.2",
        schema_sha256=UNIVERSAL_GUARD_SCHEMA_SHA256,
        prompt_sha256=UNIVERSAL_GUARD_PROMPT_SHA256,
        target_version=7,
    )


def security_positive() -> UniversalGuardOutput:
    return UniversalGuardOutput.model_validate(
        {
            "parent_should_know": True,
            "reason": "threat",
            "evidence_message_ids": ["M2"],
            "parent_message": "נועה מאוימת.",
            "notification_type": "security",
        }
    )


def exposure_positive() -> UniversalGuardOutput:
    return UniversalGuardOutput.model_validate(
        {
            "parent_should_know": True,
            "reason": "exposed",
            "evidence_message_ids": ["M2"],
            "parent_message": "נועה נחשפת.",
            "notification_type": "exposure",
        }
    )


def negative() -> UniversalGuardOutput:
    return UniversalGuardOutput.model_validate(
        {
            "parent_should_know": False,
            "reason": "ordinary",
            "evidence_message_ids": [],
            "parent_message": None,
            "notification_type": None,
        }
    )


def test_security_positive_mapping() -> None:
    result = adapt(security_positive())
    assert result.security.parent_should_know is True
    assert result.exposure.significant_exposure is False
    assert result.security.category is None
    assert result.security.child_role is ChildRole.UNKNOWN
    assert result.exposure.category is None
    assert result.security.summary == "נועה מאוימת."
    assert result.security.reason == "threat"
    assert result.security.evidence_message_ids == ("uuid-latest",)
    assert result.exposure.evidence_message_ids == ()
    assert result.security.parent_should_know is True
    assert result.security.first_detected_at is not None
    assert result.security.last_evidence_at is not None


def test_exposure_positive_mapping_keeps_security_negative() -> None:
    result = adapt(exposure_positive())
    assert result.security.parent_should_know is False
    assert result.exposure.significant_exposure is True
    assert result.exposure.summary == "נועה נחשפת."
    assert result.exposure.evidence_message_ids == ("uuid-latest",)
    assert result.security.summary == ""
    assert result.security.first_detected_at is None


def test_negative_mapping() -> None:
    result = adapt(negative())
    assert result.security.parent_should_know is False
    assert result.exposure.significant_exposure is False
    assert result.security.summary == ""
    assert result.exposure.summary == ""
    assert result.security.evidence_message_ids == ()
    assert result.exposure.evidence_message_ids == ()


def test_private_chat_exposure_row_persisted() -> None:
    # U can route exposure for private chats — the exposure-mapped row is
    # produced regardless of channel.
    result = adapt(exposure_positive())
    assert result.exposure.significant_exposure is True
    assert result.exposure.chat_type == "private"


def test_never_both_positive() -> None:
    security = adapt(security_positive())
    exposure = adapt(exposure_positive())
    negative_result = adapt(negative())
    for result in (security, exposure, negative_result):
        positive_arms = sum(
            1
            for value in (
                result.security.parent_should_know,
                result.exposure.significant_exposure,
            )
            if value is True
        )
        assert positive_arms <= 1


def test_versions_and_metadata_persisted() -> None:
    result = adapt(security_positive())
    for assessment in (result.security, result.exposure):
        assert assessment.model == "gpt-6-luna"
        assert assessment.prompt_version == "universal-intent-general-he-v2"
        assert assessment.analyzer_version == "2026-12-20.2"
        assert assessment.diagnostics["analysis_mode"] == "universal"
        assert assessment.diagnostics["notification_type"] == "security"
        assert assessment.diagnostics["universal_decision_id"] == result.decision_id
        assert assessment.diagnostics["previous_message_ids"] == ["uuid-prev"]
        assert assessment.diagnostics["latest_message_ids"] == ["uuid-latest"]
        assert assessment.diagnostics["schema_sha256"] == UNIVERSAL_GUARD_SCHEMA_SHA256
        assert assessment.diagnostics["prompt_sha256"] == UNIVERSAL_GUARD_PROMPT_SHA256
    assert result.exposure.target_version == 7


def test_input_ids_and_hash_are_the_exact_model_input() -> None:
    universal_input = make_input()
    result = adapt(security_positive())
    assert result.security.input_message_ids == ("uuid-prev", "uuid-latest")
    assert result.exposure.input_message_ids == ("uuid-prev", "uuid-latest")
    assert result.security.input_content_hash == universal_input_hash(universal_input)
    assert result.exposure.input_content_hash == universal_input_hash(universal_input)


def test_input_hash_is_over_serialized_bytes() -> None:
    universal_input = make_input()
    import hashlib

    expected = hashlib.sha256(universal_input.serialized.encode("utf-8")).hexdigest()
    assert universal_input_hash(universal_input) == expected
    # A different serialized input hashes differently.
    other = make_input()
    object.__setattr__(other, "serialized", universal_input.serialized + " ")
    assert universal_input_hash(other) != expected


def test_evidence_resolution_through_short_id_map() -> None:
    output = UniversalGuardOutput.model_validate(
        {
            "parent_should_know": True,
            "reason": "both sections",
            "evidence_message_ids": ["M1", "M2"],
            "parent_message": "הודעה בעברית.",
            "notification_type": "security",
        }
    )
    result = adapt(output)
    assert result.security.evidence_message_ids == ("uuid-prev", "uuid-latest")
