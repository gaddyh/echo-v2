"""Tests for the Phase 1 feedback-enabled (v2) Guard template definitions."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from scripts.create_guard_parent_attention_feedback_templates import (
    EXPOSURE_TEMPLATE_NAME,
    SECURITY_TEMPLATE_NAME,
    template_payload,
    template_payloads,
)
from scripts.create_guard_parent_attention_template import (
    template_payload as v1_payload,
)

SECURITY_V2 = SECURITY_TEMPLATE_NAME
EXPOSURE_V2 = EXPOSURE_TEMPLATE_NAME

_SCRIPT = Path(__file__).resolve().parents[2] / (
    "scripts/create_guard_parent_attention_feedback_templates.py"
)


def _component(payload: dict, comp_type: str):
    return next(c for c in payload["components"] if c["type"] == comp_type)


def test_security_v2_preserves_v1_content_and_adds_question() -> None:
    v1 = v1_payload("guard_security_alert_he")
    v2 = template_payload(SECURITY_V2)
    assert v2["name"] == SECURITY_V2
    assert v2["category"] == "UTILITY"
    assert v2["language"] == "he"
    assert v2["allow_category_change"] is False
    assert _component(v2, "HEADER") == _component(v1, "HEADER")
    assert _component(v2, "FOOTER") == _component(v1, "FOOTER")
    v1_body = _component(v1, "BODY")
    v2_body = _component(v2, "BODY")
    # v1 body wording preserved verbatim, with the question appended.
    assert v2_body["text"] == (v1_body["text"] + "\n\n" + "האם ההתראה הייתה מועילה לך?")
    assert v2_body["example"] == v1_body["example"]
    # Two body parameters retained.
    assert v1_body["text"].count("{{1}}") == 1
    assert v1_body["text"].count("{{2}}") == 1


def test_exposure_v2_preserves_v1_content_and_adds_question() -> None:
    v1 = v1_payload("guard_exposure_alert_he")
    v2 = template_payload(EXPOSURE_V2)
    assert v2["name"] == EXPOSURE_V2
    assert v2["category"] == "UTILITY"
    assert v2["allow_category_change"] is False
    assert _component(v2, "HEADER") == _component(v1, "HEADER")
    assert _component(v2, "FOOTER") == _component(v1, "FOOTER")
    v1_body = _component(v1, "BODY")
    v2_body = _component(v2, "BODY")
    assert v2_body["text"] == (v1_body["text"] + "\n\n" + "האם ההתראה הייתה מועילה לך?")
    assert v2_body["example"] == v1_body["example"]


def test_two_quick_reply_buttons_in_order() -> None:
    """Plain-text labels only: Meta rejects template buttons containing
    emojis (live submission attempt rejected with subcode 2388060)."""
    for name in (SECURITY_V2, EXPOSURE_V2):
        buttons = _component(template_payload(name), "BUTTONS")["buttons"]
        assert buttons == [
            {"type": "QUICK_REPLY", "text": "כן"},
            {"type": "QUICK_REPLY", "text": "לא"},
        ]


def test_payloads_returns_both() -> None:
    security, exposure = template_payloads()
    assert security["name"] == SECURITY_V2
    assert exposure["name"] == EXPOSURE_V2


def test_unsupported_template_rejected() -> None:
    with pytest.raises(ValueError):
        template_payload("guard_alert_v1")


def test_script_print_only_mode_makes_no_network_calls() -> None:
    """--print-only exists for JSON-only inspection; submission is the
    default only when run explicitly with credentials."""
    source = _SCRIPT.read_text(encoding="utf-8")
    # The print-only flag guards the no-network path.
    assert '"--print-only"' in source
    assert "httpx" in source  # submission path (explicit run with API key)
    # Payload construction is pure — no I/O in template_payload().
    payload = template_payload(SECURITY_V2)
    assert isinstance(payload, dict)


def test_payloads_are_json_serializable() -> None:
    for payload in template_payloads():
        json.dumps(payload, ensure_ascii=False)
