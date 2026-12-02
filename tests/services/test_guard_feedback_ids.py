"""Tests for the Guard feedback ID helpers and payload grammar."""

from __future__ import annotations

from uuid import NAMESPACE_URL, uuid4, uuid5

from echo_v2.services.guard_feedback_ids import (
    build_fallback_template,
    build_feedback_template,
    guard_feedback_button_payloads,
    is_guard_feedback_payload,
    parse_guard_feedback_payload,
    scheduled_action_id,
    trim_exposure_summary,
)

ACTION_ID = "11111111-1111-1111-1111-111111111111"


def test_scheduled_action_id_matches_create_once_formula() -> None:
    """The helper is the exact formula SchedulingService.create_once uses."""
    user_id = str(uuid4())
    request_id = "guard-incident:inc-1:guardian:v1"
    assert scheduled_action_id(user_id, request_id) == str(
        uuid5(NAMESPACE_URL, f"echo:send:{user_id}:{request_id}")
    )


def test_button_payloads_embed_action_id() -> None:
    assert guard_feedback_button_payloads(ACTION_ID) == [
        f"guard:feedback:{ACTION_ID}:yes",
        f"guard:feedback:{ACTION_ID}:no",
    ]


def test_parse_valid_payloads() -> None:
    for answer, helpful in [("yes", True), ("no", False)]:
        parsed = parse_guard_feedback_payload(f"guard:feedback:{ACTION_ID}:{answer}")
        assert parsed is not None
        action_id, result = parsed
        assert str(action_id) == ACTION_ID
        assert result is helpful


def test_parse_rejects_malformed_payloads() -> None:
    assert parse_guard_feedback_payload(None) is None
    assert parse_guard_feedback_payload("") is None
    assert parse_guard_feedback_payload("guard:feedback::yes") is None
    assert parse_guard_feedback_payload("guard:feedback:not-a-uuid:yes") is None
    assert parse_guard_feedback_payload(f"guard:feedback:{ACTION_ID}:maybe") is None
    assert parse_guard_feedback_payload(f"guard:feedback:{ACTION_ID}:YES") is None
    assert parse_guard_feedback_payload(f"guard:feedback:{ACTION_ID}") is None
    assert parse_guard_feedback_payload(f"guard:feedback:{ACTION_ID}:yes:extra") is None
    assert parse_guard_feedback_payload(f"action:{ACTION_ID}:handled") is None


def test_parse_rejects_non_canonical_uuid_forms() -> None:
    """Payloads are always embedded lowercase; anything else is not ours."""
    lettered = "abcdefab-abcd-abcd-abcd-abcdefabcdef"
    assert (
        parse_guard_feedback_payload(f"guard:feedback:{lettered.upper()}:yes") is None
    )
    assert (
        parse_guard_feedback_payload(f"guard:feedback:{lettered.replace('-', '')}:yes")
        is None
    )
    assert parse_guard_feedback_payload(f"guard:feedback:{lettered}:yes") is not None


def test_is_guard_feedback_namespace() -> None:
    assert is_guard_feedback_payload(f"guard:feedback:{ACTION_ID}:yes") is True
    # Malformed payloads still match the namespace — the handler consumes
    # the entire namespace so nothing leaks to generic handlers.
    assert is_guard_feedback_payload("guard:feedback:junk:yes") is True
    assert is_guard_feedback_payload("guard:feedback:") is True
    assert is_guard_feedback_payload("guard:reconnect") is False
    assert is_guard_feedback_payload("action:123:handled") is False
    assert is_guard_feedback_payload("dismiss:123:not_waiting") is False
    assert is_guard_feedback_payload(None) is False


def test_trim_exposure_summary_removes_exactly_one_period() -> None:
    assert trim_exposure_summary("סיכום.") == "סיכום"
    assert trim_exposure_summary("סיכום") == "סיכום"
    assert trim_exposure_summary("סיכום..") == "סיכום."
    assert trim_exposure_summary("") == ""
    assert trim_exposure_summary("...") == ".."


def test_build_feedback_template_carries_buttons() -> None:
    template = build_feedback_template(
        template_name="guard_security_alert_he_v2",
        language="he",
        body_params=["שי", "summary"],
        action_id=ACTION_ID,
    )
    assert template["name"] == "guard_security_alert_he_v2"
    assert template["language"] == "he"
    assert template["body_params"] == ["שי", "summary"]
    assert template["quick_reply_payloads"] == guard_feedback_button_payloads(ACTION_ID)


def test_build_fallback_template_has_no_buttons() -> None:
    template = build_fallback_template(
        template_name="guard_security_alert_he",
        language="he",
        body_params=["שי", "summary"],
    )
    assert template == {
        "name": "guard_security_alert_he",
        "language": "he",
        "body_params": ["שי", "summary"],
    }
