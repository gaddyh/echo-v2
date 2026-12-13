"""Tests for the Newsletter Guard judge contract (binary corrections)."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from echo_v2.services.guard_judge import (
    NEWSLETTER_JUDGE_PROMPT_VERSION,
    NewsletterExpectedCorrection,
    NewsletterJudgeOutput,
)


def _correction(**overrides: object) -> dict[str, object]:
    values: dict[str, object] = {
        "decision": True,
        "evidence_message_ids": ["m1"],
    }
    values.update(overrides)
    return values


def _output(**overrides: object) -> dict[str, object]:
    values: dict[str, object] = {
        "verdict": "incorrect",
        "score": 0.0,
        "explanation": "the decision is wrong",
        "failure_categories": ["potential_false_positive"],
        "expected_correction": _correction(),
        "evidence_message_ids": ["m1"],
    }
    values.update(overrides)
    return values


def test_binary_correction_contract_null_is_unrepresentable() -> None:
    # Amendment 3: no bare null corrections — the corrected decision is a
    # strict boolean by schema, not by convention.
    with pytest.raises(ValidationError):
        NewsletterExpectedCorrection(decision=None, evidence_message_ids=[])  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        NewsletterExpectedCorrection(decision="true", evidence_message_ids=[])  # type: ignore[arg-type]


def test_correction_has_no_child_role_or_category_fields() -> None:
    schema = NewsletterExpectedCorrection.model_json_schema()
    assert schema["additionalProperties"] is False
    assert set(schema["required"]) == {"decision", "evidence_message_ids"}
    with pytest.raises(ValidationError):
        NewsletterExpectedCorrection(
            decision=True,
            evidence_message_ids=[],
            child_role="target",  # type: ignore[call-arg]
        )


def test_incorrect_verdict_requires_correction_and_category() -> None:
    with pytest.raises(ValidationError):
        NewsletterJudgeOutput(**_output(expected_correction=None))
    with pytest.raises(ValidationError):
        NewsletterJudgeOutput(**_output(failure_categories=[]))


def test_correct_verdict_forbids_correction_and_categories() -> None:
    # correct + an expected correction is present -> rejected
    with pytest.raises(ValidationError):
        NewsletterJudgeOutput(
            **_output(verdict="correct", score=1.0, failure_categories=[])
        )
    # correct + failure categories are present -> rejected
    with pytest.raises(ValidationError):
        NewsletterJudgeOutput(
            **_output(verdict="correct", score=1.0, expected_correction=None)
        )
    # correct with neither is the valid form
    parsed = NewsletterJudgeOutput(
        **_output(
            verdict="correct",
            score=1.0,
            expected_correction=None,
            failure_categories=[],
        )
    )
    assert parsed.verdict == "correct"


def test_score_must_match_verdict() -> None:
    with pytest.raises(ValidationError):
        NewsletterJudgeOutput(
            **_output(
                verdict="correct",
                score=0.0,
                expected_correction=None,
                failure_categories=[],
            )
        )
    with pytest.raises(ValidationError):
        NewsletterJudgeOutput(
            **_output(verdict="uncertain", score=0.0, expected_correction=None)
        )


def test_failure_categories_restricted_to_newsletter_vocabulary() -> None:
    with pytest.raises(ValidationError):
        NewsletterJudgeOutput(
            **_output(failure_categories=["child_role_misidentified"])
        )
    # The newsletter vocabulary is accepted.
    parsed = NewsletterJudgeOutput(**_output(failure_categories=["policy_violation"]))
    assert parsed.failure_categories == ["policy_violation"]


def test_prompt_version_constant() -> None:
    assert NEWSLETTER_JUDGE_PROMPT_VERSION == "guard-newsletter-judge-v1"
