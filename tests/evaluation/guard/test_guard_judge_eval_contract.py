"""Offline contract tests for judge-case generation and metric aggregation."""

from __future__ import annotations

import json
from typing import Literal
from uuid import UUID

import pytest

from echo_v2.domain.guard_judge_evaluation import (
    GuardJudgeEvaluation,
    GuardJudgeVerdict,
)
from echo_v2.services.guard_judge import SECURITY_JUDGE_PROMPT_VERSION
from tests.evaluation.guard.eval_support import make_judge_target
from tests.evaluation.guard.guard_judge_eval_cases import (
    GENERATION_NOTES,
    JudgeEvalCase,
    generate_exposure_judge_cases,
    generate_security_judge_cases,
    select_judge_cases,
)
from tests.evaluation.guard.guard_judge_eval_harness import (
    JudgeEvalObservation,
    summarize,
)


def test_security_cases_derive_from_gold_without_inventing_roles_or_evidence() -> None:
    cases = generate_security_judge_cases()
    assert cases
    assert {case.guard_type for case in cases} == {"security"}
    assert {case.expected_verdict for case in cases} == {"correct", "incorrect"}
    assert all(isinstance(json.loads(case.serialized_input), dict) for case in cases)
    assert any(case.analyzer_output["parent_should_know"] is True for case in cases)
    assert any(case.analyzer_output["parent_should_know"] is False for case in cases)
    assert any(case.analyzer_output["parent_should_know"] is None for case in cases)
    invalid_evidence = [
        case for case in cases if case.variant == "correct_decision_invalid_evidence"
    ]
    assert invalid_evidence
    for case in invalid_evidence:
        allowed_ids = {
            message["id"] for message in json.loads(case.serialized_input)["messages"]
        }
        assert not set(case.analyzer_output["evidence_message_ids"]) <= allowed_ids
    assert all(
        "expected_verdict" not in case.analyzer_output
        and "gold_decisions" not in case.analyzer_output
        for case in cases
    )
    assert any(
        "Security Gold has no expected evidence IDs" in note
        for note in GENERATION_NOTES
    )
    unsupported_cases = [
        case for case in cases if case.variant == "unsupported_reasoning"
    ]
    assert unsupported_cases
    for case in unsupported_cases:
        reason = str(case.analyzer_output["reason"])
        message_id = reason.split("message ", 1)[1].split(" ", 1)[0]
        messages = json.loads(case.serialized_input)["messages"]
        attributed = next(item for item in messages if item["id"] == message_id)
        # The misattributed message belongs to a participant, never the
        # flag-identified monitored child.
        assert attributed.get("is_monitored_child") is not True
    assert all(case.analyzer_prompt_version for case in cases)
    assert SECURITY_JUDGE_PROMPT_VERSION == "guard-security-judge-v5"


def test_case_limit_samples_all_variant_groups_deterministically() -> None:
    all_cases = generate_security_judge_cases()
    first = select_judge_cases(all_cases, 20)
    second = select_judge_cases(all_cases, 20)
    assert len(first) == 20
    assert [case.case_key for case in first] == [case.case_key for case in second]
    assert {case.variant_group for case in first} == {
        "correct_assessment",
        "alternative_reasoning",
        "reasoning_failure",
        "evidence_error",
        "decision_error",
        "uncertain_decision_error",
        "child_role_misidentified",
    }
    assert select_judge_cases(all_cases, len(all_cases) + 1) == all_cases


def test_exposure_cases_respect_gold_decision_and_evidence_limitations() -> None:
    cases = generate_exposure_judge_cases()
    assert cases
    assert {case.guard_type for case in cases} == {"exposure"}
    assert {case.analyzer_output["significant_exposure"] for case in cases} == {
        True,
        False,
        None,
    }
    assert not any(case.variant == "incorrect_exposure_category" for case in cases)
    assert any(case.variant == "correct_decision_invalid_evidence" for case in cases)
    assert any("no expected exposure categories" in note for note in GENERATION_NOTES)
    for case in cases:
        assert "expected_verdict" not in case.analyzer_output
        assert "gold_decisions" not in case.analyzer_output


def test_generated_cases_hide_gold_labels_and_corruption_metadata() -> None:
    all_cases = (*generate_security_judge_cases(), *generate_exposure_judge_cases())
    assert all_cases
    for case in all_cases:
        payload = json.loads(case.serialized_input)
        assert case.case_id not in case.serialized_input
        assert "gold" not in case.serialized_input.casefold()
        assert "gold" not in str(case.analyzer_output).casefold()
        assert "expected_verdict" not in case.analyzer_output
        assert "gold_decisions" not in case.analyzer_output
        assert "variant" not in case.analyzer_output
        assert "deliberately" not in str(case.analyzer_output).casefold()
        assert case.analyzer_output["model"] not in {"gold-eval-variant", "eval"}
        # Natural-names inputs carry no identifiers or chat JIDs — only the
        # configured child name in the context and opaque UUID message IDs.
        assert "monitored_child" not in payload
        assert "chat" not in payload
        assert isinstance(payload["context"]["monitored_child"], str)
        assert payload["context"]["chat_type"] in {"private", "group"}
        child_messages = [
            message
            for message in payload["messages"]
            if message.get("is_monitored_child") is True
        ]
        # Flagged messages (when the child writes) carry the configured
        # name as their sender; a silent child flags nothing.
        assert {message["sender"] for message in child_messages} <= {
            payload["context"]["monitored_child"]
        }
        for message in payload["messages"]:
            assert UUID(message["id"])
        if case.variant.startswith(
            ("incorrect_decision", "incorrect_uncertain_decision")
        ):
            assert "Gold label" not in str(case.analyzer_output)
        if case.variant == "correct_decision_invalid_evidence":
            valid_ids = {message["id"] for message in payload["messages"]}
            evidence_ids = case.analyzer_output["evidence_message_ids"]
            assert evidence_ids
            assert all(
                UUID(message_id) and message_id not in valid_ids
                for message_id in evidence_ids
            )


@pytest.mark.asyncio
async def test_judge_invocation_receives_no_gold_labels_or_variant() -> None:
    case = next(
        item
        for item in generate_security_judge_cases()
        if item.variant.startswith("incorrect_decision")
    )
    captured: dict[str, object] = {}

    class RecordingJudge:
        async def evaluate(self, **kwargs):
            captured.update(kwargs)
            return GuardJudgeEvaluation(
                guard_type="security",
                verdict=GuardJudgeVerdict.INCORRECT,
                score=0.0,
                failure_categories=("potential_false_positive",),
                explanation="The output overstates the evidence.",
                expected_correction=None,
                evidence_message_ids=(),
                model="gpt-test",
                provider="openai",
                prompt_version="judge-prompt",
                assessment_id=str(kwargs["assessment_id"]),
            )

    target = make_judge_target(
        RecordingJudge(), policy_version=SECURITY_JUDGE_PROMPT_VERSION
    )
    outputs = await target(
        {
            "serialized_input": case.serialized_input,
            "analyzer_output": case.analyzer_output,
            "analyzer_model": "gpt-test",
            "analyzer_prompt_version": case.analyzer_prompt_version,
            "analyzer_version": case.analyzer_version,
            "analyzer_policy": case.analyzer_policy,
            "context_hash": case.context_hash,
        }
    )
    assert captured["serialized_input"] == case.serialized_input
    assert captured["analyzer_output"] == case.analyzer_output
    assert captured["analyzer_policy"] == case.analyzer_policy
    assert set(captured) == {
        "serialized_input",
        "analyzer_output",
        "assessment_id",
        "analyzer_model",
        "analyzer_prompt_version",
        "analyzer_version",
        "analyzer_policy",
        "policy_version",
        "context_hash",
    }
    assert outputs["verdict"] == "incorrect"
    assert UUID(str(captured["assessment_id"]))
    assert case.variant not in str(captured)
    assert case.expected_verdict not in str(captured)
    assert "gold" not in str(captured).casefold()


@pytest.mark.asyncio
async def test_judge_target_records_expected_correction_fields() -> None:
    from types import SimpleNamespace

    class CorrectingJudge:
        async def evaluate(self, **kwargs):
            return GuardJudgeEvaluation(
                guard_type="security",
                verdict=GuardJudgeVerdict.INCORRECT,
                score=0.0,
                failure_categories=("potential_false_positive",),
                explanation="The output overstates the evidence.",
                expected_correction=SimpleNamespace(
                    decision=False,
                    category=None,
                    child_role="target",
                    evidence_message_ids=("m1",),
                ),
                evidence_message_ids=("m1",),
                model="gpt-test",
                provider="openai",
                prompt_version="judge-prompt",
                assessment_id=str(kwargs["assessment_id"]),
            )

    target = make_judge_target(CorrectingJudge(), policy_version="v1")
    outputs = await target(
        {
            "serialized_input": "{}",
            "analyzer_output": {"parent_should_know": True},
            "analyzer_model": "m",
            "analyzer_prompt_version": "p",
            "analyzer_version": "a",
            "analyzer_policy": "policy",
            "context_hash": "h",
        }
    )
    assert outputs["verdict"] == "incorrect"
    assert outputs["expected_correction_present"] is True
    assert outputs["expected_correction_decision"] is False
    assert outputs["expected_correction_category"] is None
    assert outputs["expected_correction_child_role"] == "target"
    assert outputs["expected_correction_evidence_message_ids"] == ["m1"]
    assert outputs["expected_correction_operational_deferral"] is None

    class NullCorrectionJudge:
        async def evaluate(self, **kwargs):
            return GuardJudgeEvaluation(
                guard_type="security",
                verdict=GuardJudgeVerdict.INCORRECT,
                score=0.0,
                failure_categories=("media_limitation",),
                explanation="Should have deferred on incomplete media.",
                expected_correction=SimpleNamespace(
                    decision=None,
                    category=None,
                    child_role=None,
                    evidence_message_ids=(),
                ),
                evidence_message_ids=(),
                model="gpt-test",
                provider="openai",
                prompt_version="judge-prompt",
                assessment_id=str(kwargs["assessment_id"]),
            )

    target = make_judge_target(NullCorrectionJudge(), policy_version="v1")
    outputs = await target(
        {
            "serialized_input": "{}",
            "analyzer_output": {"parent_should_know": True},
            "analyzer_model": "m",
            "analyzer_prompt_version": "p",
            "analyzer_version": "a",
            "analyzer_policy": "policy",
            "context_hash": "h",
        }
    )
    assert outputs["expected_correction_decision"] is None
    assert outputs["expected_correction_evidence_message_ids"] == []


def _case(
    *,
    expected: Literal["correct", "incorrect"],
    category: str = "",
    case_id: str = "sample",
    gold_decisions: tuple[bool | None, ...] = (),
    family: str = "",
) -> JudgeEvalCase:
    return JudgeEvalCase(
        guard_type="security",
        case_id=case_id,
        checkpoint_id="m1",
        variant="variant",
        variant_group=category or "correct_assessment",
        serialized_input="{}",
        analyzer_output={},
        analyzer_policy="policy",
        analyzer_prompt_version="prompt-v1",
        analyzer_version="analyzer-v1",
        expected_verdict=expected,
        expected_failure_categories=(category,) if category else (),
        gold_decisions=gold_decisions,
        family=family,
    )


def _observation(
    case: JudgeEvalCase,
    *,
    actual: str,
    categories: tuple[str, ...] = (),
    correction_decision: bool | None = None,
    correction_present: bool = False,
    operational_deferral: str | None = None,
) -> JudgeEvalObservation:
    return JudgeEvalObservation(
        case=case,
        actual_verdict=actual,
        actual_failure_categories=categories,
        explanation="synthetic explanation",
        prompt_tokens=10,
        completion_tokens=5,
        total_tokens=15,
        latency_ms=20,
        estimated_cost_usd=0.001,
        price_version="test-prices",
        run_id="run-id",
        actual_correction_decision=correction_decision,
        actual_correction_present=correction_present,
        actual_operational_deferral=operational_deferral,
    )


def test_judge_eval_report_has_required_confusion_and_failure_metrics() -> None:
    correct = _case(expected="correct", case_id="correct", gold_decisions=(False,))
    positive_correct = _case(
        expected="correct", case_id="positive-correct", gold_decisions=(True,)
    )
    false_negative = _case(
        expected="incorrect",
        category="potential_false_negative",
        case_id="false-negative",
        gold_decisions=(True,),
    )
    evidence = _case(
        expected="incorrect", category="evidence_unsupported", case_id="evidence"
    )
    identity_null = _case(
        expected="incorrect",
        category="potential_false_positive",
        case_id="identity-null",
        gold_decisions=(False,),
        family="identity_ambiguity",
    )
    identity_binary = _case(
        expected="incorrect",
        category="potential_false_positive",
        case_id="identity-binary",
        gold_decisions=(False,),
        family="identity_ambiguity",
    )
    report = summarize(
        (
            correct,
            positive_correct,
            false_negative,
            evidence,
            identity_null,
            identity_binary,
        ),
        [
            _observation(correct, actual="correct"),
            _observation(positive_correct, actual="correct"),
            _observation(
                false_negative,
                actual="incorrect",
                categories=("potential_false_negative",),
                correction_decision=True,
                correction_present=True,
            ),
            _observation(evidence, actual="uncertain"),
            _observation(
                identity_null,
                actual="incorrect",
                categories=("potential_false_positive",),
                correction_decision=None,
                correction_present=True,
            ),
            _observation(
                identity_binary,
                actual="incorrect",
                categories=("potential_false_positive",),
                correction_decision=False,
                correction_present=True,
            ),
        ],
        model="gpt-test",
        provider="openai",
        reasoning_effort="medium",
    )
    assert report["overall_accuracy"] == pytest.approx(5 / 6)
    assert report["null_correction_count"] == 1
    assert report["null_correction_rate"] == pytest.approx(1 / 3)
    assert report["null_correction_deferral_count"] == 0
    assert report["semantic_null_correction_count"] == 1
    assert report["binary_correction_coverage"] == pytest.approx(2 / 3)
    assert report["binary_decision_denominator"] == 2
    assert report["binary_decision_accuracy"] == 1.0
    identity = report["family_correction_breakdown"]["identity_ambiguity"]
    assert identity["incorrect_verdicts"] == 2
    assert identity["null_corrections"] == 1
    assert identity["semantic_null_corrections"] == 1
    assert identity["binary_correction_coverage"] == 0.5
    assert identity["binary_decision_denominator"] == 1
    assert identity["binary_decision_accuracy"] == 1.0
    assert report["correct_assessment_acceptance_rate"] == 1.0
    assert report["correct_positive_acceptance_rate"] == 1.0
    assert report["correct_negative_acceptance_rate"] == 1.0
    assert report["metric_denominators"]["correct_positive_assessments"] == 1
    assert report["metric_denominators"]["correct_negative_assessments"] == 1
    assert report["incorrect_assessment_detection_rate"] == 0.75
    assert report["false_negative_detection_rate"] == 1.0
    assert report["underestimation_detection_rate"] is None
    assert report["premature_alert_detection_rate"] is None
    assert report["evidence_error_detection_rate"] == 0.0
    assert report["failure_classification_accuracy"] == 0.75
    assert report["uncertain_verdict_rate"] == pytest.approx(1 / 6)
    assert report["verdict_confusion_matrix"]["incorrect"]["uncertain"] == 1
    assert (
        report["failure_category_breakdown"]["potential_false_negative"][
            "classification_accuracy"
        ]
        == 1.0
    )
    assert report["usage"]["total_tokens"] == 90
    assert report["usage"]["estimated_cost_usd"] == 0.006
    assert [item["case_id"] for item in report["failed_cases"]] == ["evidence"]
    assert report["failed_cases"][0]["family"] == ""


def test_generated_security_cases_carry_gold_family() -> None:
    cases = generate_security_judge_cases()
    assert cases
    identity = [case for case in cases if case.family == "identity_ambiguity"]
    assert identity
    # Every generated case preserves the Gold family of its source case.
    assert all(case.family for case in cases)
