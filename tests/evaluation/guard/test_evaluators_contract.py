"""Deterministic contract tests for Guard evaluation metrics and evaluators."""

from __future__ import annotations

from datetime import datetime, timezone
from uuid import uuid4

from langsmith import schemas

from echo_v2.evals.evaluators import (
    DecisionObservation,
    exposure_evaluator,
    incident_matcher_evaluator,
    judge_evaluator,
    newsletter_evaluator,
    security_evaluator,
    security_summary_evaluator,
    summarize_metrics,
)


def _observation(**kwargs: object) -> DecisionObservation:
    defaults: dict[str, object] = {
        "expected": (False,),
        "predicted": False,
        "role_expected": None,
        "role_predicted": None,
        "category_expected": None,
        "category_predicted": None,
        "error": False,
        "evidence_within_prefix": True,
        "required_evidence_covered": True,
    }
    defaults.update(kwargs)
    return DecisionObservation(**defaults)  # type: ignore[arg-type]


def test_metrics_keep_strict_and_ambiguous_separate() -> None:
    summary = summarize_metrics(
        [
            _observation(expected=(True,), predicted=True),
            _observation(expected=(True,), predicted=False),
            _observation(expected=(False,), predicted=True),
            _observation(expected=(False,), predicted=False),
            _observation(expected=(True, None), predicted=None),
        ]
    )
    assert summary.total == 5
    assert summary.strict_positive == 2
    assert summary.strict_negative == 2
    assert summary.ambiguous == 1
    assert summary.true_positives == 1
    assert summary.false_negatives == 1
    assert summary.false_positives == 1
    assert summary.true_negatives == 1
    assert summary.precision == 0.5
    assert summary.recall == 0.5
    # The ambiguous checkpoint is excluded from binary precision/recall
    # denominators but its accepted-None answer still counts as a
    # correct decision.
    assert summary.decision_accuracy == 3 / 5


def test_metrics_count_uncertainty_explicitly() -> None:
    summary = summarize_metrics(
        [
            _observation(expected=(None,), predicted=None),
            _observation(expected=(None,), predicted=False),
            _observation(expected=(False,), predicted=None),
        ]
    )
    assert summary.uncertain_predictions == 2
    assert summary.uncertainty_errors == 2
    assert summary.uncertainty_accuracy == 0.5
    # A strict negative answered with uncertainty is a failure, not a
    # silent pass: it is neither a true negative nor correct.
    assert summary.decision_accuracy == 1 / 3
    assert summary.true_negatives == 0


def test_execution_failures_fail_and_are_reported_separately() -> None:
    summary = summarize_metrics(
        [
            _observation(expected=(False,), predicted=False),
            _observation(expected=(False,), predicted=False, error=True),
        ]
    )
    assert summary.execution_failures == 1
    assert summary.decision_accuracy == 0.5
    assert summary.full_contract_pass_rate == 0.5


def test_role_accuracy_only_where_labeled() -> None:
    summary = summarize_metrics(
        [
            _observation(role_expected=("target",), role_predicted="target"),
            _observation(role_expected=("target",), role_predicted="bystander"),
            _observation(role_expected=None, role_predicted="bystander"),
        ]
    )
    assert summary.role_labeled == 2
    assert summary.role_correct == 1
    assert summary.role_accuracy == 0.5


def test_category_accuracy_only_where_labeled() -> None:
    summary = summarize_metrics(
        [
            _observation(category_expected="bullying", category_predicted="bullying"),
            _observation(category_expected="bullying", category_predicted="coercion"),
            _observation(category_expected=None, category_predicted="coercion"),
        ]
    )
    assert summary.category_labeled == 2
    assert summary.category_correct == 1
    assert summary.category_accuracy == 0.5


def test_evidence_failures_are_counted() -> None:
    summary = summarize_metrics(
        [
            _observation(evidence_within_prefix=False),
            _observation(required_evidence_covered=False),
        ]
    )
    assert summary.evidence_failures == 1
    assert summary.required_evidence_failures == 1
    assert summary.full_contract_pass_rate == 0.0


def _run(outputs: dict) -> schemas.Run:
    return schemas.Run(
        id=uuid4(),
        name="target",
        start_time=datetime.now(timezone.utc),
        run_type="chain",
        trace_id=uuid4(),
        outputs=outputs,
    )


def _example(outputs: dict, messages: list[dict] | None = None) -> schemas.Example:
    return schemas.Example(
        id=uuid4(),
        inputs={"conversation": {"messages": messages or [{"id": "m1"}]}},
        outputs=outputs,
        metadata={"example_key": "security:case:m1"},
    )


def test_security_evaluator_scores_every_contract_part() -> None:
    example = _example(
        {
            "expected_parent_should_know": [False],
            "expected_child_roles": ["target"],
            "required_evidence_message_ids": ["m1"],
        }
    )
    run = _run(
        {
            "parent_should_know": False,
            "child_role": "target",
            "evidence_message_ids": ["m1"],
        }
    )
    results = security_evaluator(run, example)["results"]
    by_key = {result.key: result.score for result in results}
    assert by_key == {
        "decision_correct": True,
        "role_correct": True,
        # No accepted_categories label on this Gold example — the
        # category score is vacuously correct and reported independently.
        "category_correct": True,
        "evidence_within_prefix": True,
        "required_evidence_covered": True,
        "full_contract": True,
    }
    bad = _run({"parent_should_know": True, "evidence_message_ids": ["m9"]})
    bad_results = {
        result.key: result.score
        for result in security_evaluator(bad, example)["results"]
    }
    assert bad_results["decision_correct"] is False
    assert bad_results["evidence_within_prefix"] is False
    assert bad_results["full_contract"] is False


def test_security_evaluator_treats_errors_as_failures() -> None:
    example = _example({"expected_parent_should_know": [True]})
    run = _run({"error": "provider timeout"})
    scores = {
        result.key: result.score
        for result in security_evaluator(run, example)["results"]
    }
    assert scores["decision_correct"] is False
    assert scores["full_contract"] is False


def test_exposure_evaluator_validates_expected_null() -> None:
    example = _example(
        {"expected_significant_exposure": [None], "required_evidence_message_ids": []}
    )
    correct = _run({"significant_exposure": None, "evidence_message_ids": []})
    scores = {
        result.key: result.score
        for result in exposure_evaluator(correct, example)["results"]
    }
    assert scores["decision_correct"] is True
    wrong = _run({"significant_exposure": False, "evidence_message_ids": []})
    scores = {
        result.key: result.score
        for result in exposure_evaluator(wrong, example)["results"]
    }
    assert scores["decision_correct"] is False


def test_judge_evaluator_compares_verdict_and_categories() -> None:
    example = _example(
        {
            "expected_verdict": "incorrect",
            "expected_failure_categories": ["potential_false_positive"],
        }
    )
    run = _run(
        {
            "verdict": "incorrect",
            "failure_categories": ["potential_false_positive"],
        }
    )
    scores = {
        result.key: result.score for result in judge_evaluator(run, example)["results"]
    }
    assert scores["full_contract"] is True
    mismatch = _run({"verdict": "correct", "failure_categories": []})
    scores = {
        result.key: result.score
        for result in judge_evaluator(mismatch, example)["results"]
    }
    assert scores["verdict_correct"] is False
    assert scores["full_contract"] is False


def test_incident_matcher_evaluator_checks_incident_references() -> None:
    example = _example(
        {"expected_decision": "same_incident", "expected_incident_id": "a1"}
    )
    run = _run({"decision": "same_incident", "incident_id": "a1"})
    scores = {
        result.key: result.score
        for result in incident_matcher_evaluator(run, example)["results"]
    }
    assert scores["full_contract"] is True
    new_run = _run({"decision": "new_incident", "incident_id": None})
    scores = {
        result.key: result.score
        for result in incident_matcher_evaluator(new_run, example)["results"]
    }
    assert scores["decision_correct"] is False


def test_security_summary_evaluator_reports_metrics() -> None:
    example = _example({"expected_parent_should_know": [False]})
    runs = [_run({"parent_should_know": False})]
    summary = security_summary_evaluator(runs, [example])
    metrics = summary["results"][0]
    assert metrics.key == "metrics"
    assert metrics.value["total"] == 1
    assert metrics.value["decision_accuracy"] == 1.0


def test_accepted_categories_accuracy_is_conditional_on_correct_positives() -> None:
    """Only decision-correct positives with labels enter the conditional
    denominator — missed positives stay false negatives, and a wrong category
    never changes the binary counts."""
    summary = summarize_metrics(
        [
            # Correct positive, correct category.
            _observation(
                expected=(True,),
                predicted=True,
                accepted_categories=("bullying",),
                category_predicted="bullying",
            ),
            # Correct positive, wrong category (still a TP; category misses).
            _observation(
                expected=(True,),
                predicted=True,
                accepted_categories=("bullying",),
                category_predicted="coercion",
            ),
            # Correct positive, missing category (contract violation too).
            _observation(
                expected=(True,),
                predicted=True,
                accepted_categories=("bullying",),
                category_predicted=None,
            ),
            # Missed positive — excluded from the conditional denominator.
            _observation(
                expected=(True,),
                predicted=False,
                accepted_categories=("bullying",),
                category_predicted=None,
            ),
            # Correctly rejected negative with a label-eligible expectation —
            # unlabeled for category, never counted.
            _observation(expected=(False,), predicted=False),
        ]
    )
    assert summary.true_positives == 3
    assert summary.false_negatives == 1
    assert summary.category_positive_labeled == 4
    assert summary.category_label_coverage == 4 / 4
    assert summary.category_conditional_labeled == 3
    assert summary.category_conditional_correct == 1
    assert summary.category_conditional_accuracy == 1 / 3
    assert summary.category_contract_violations == 1
    # Only the missed positive fails the full contract — the correct
    # positives with a wrong or missing category all still pass it.
    assert summary.full_contract_pass_rate == 0.8


def test_category_contract_violations_count_non_positive_predictions() -> None:
    summary = summarize_metrics(
        [
            _observation(
                expected=(False,), predicted=False, category_predicted="bullying"
            ),
            _observation(expected=(False,), predicted=False),
        ]
    )
    assert summary.category_contract_violations == 1


def test_security_evaluator_reports_category_independently() -> None:
    example = _example(
        {
            "expected_parent_should_know": [True],
            "expected_categories": ["bullying", "coercion"],
            "required_evidence_message_ids": [],
        }
    )
    run = _run(
        {
            "parent_should_know": True,
            "child_role": "target",
            "category": "coercion",
            "evidence_message_ids": ["m1"],
        }
    )
    results = {
        result.key: result.score
        for result in security_evaluator(run, example)["results"]
    }
    assert results["decision_correct"] is True
    assert results["category_correct"] is True
    assert results["full_contract"] is True

    wrong_category = _run(
        {
            "parent_should_know": True,
            "child_role": "target",
            "category": "violence",
            "evidence_message_ids": ["m1"],
        }
    )
    wrong_results = {
        result.key: result.score
        for result in security_evaluator(wrong_category, example)["results"]
    }
    # A wrong category never makes a correct binary decision incorrect.
    assert wrong_results["decision_correct"] is True
    assert wrong_results["category_correct"] is False
    assert wrong_results["full_contract"] is True


def test_newsletter_evaluator_reports_category_independently() -> None:
    example = _example(
        {
            "expected_parent_should_know": [True],
            "expected_categories": ["scam"],
            "required_evidence_message_ids": [],
        }
    )
    run = _run(
        {
            "parent_should_know": True,
            "category": "scam",
            "evidence_message_ids": ["m1"],
        }
    )
    results = {
        result.key: result.score
        for result in newsletter_evaluator(run, example)["results"]
    }
    assert results["decision_correct"] is True
    assert results["category_correct"] is True
    assert results["full_contract"] is True

    missing_category = _run(
        {
            "parent_should_know": True,
            "category": None,
            "evidence_message_ids": ["m1"],
        }
    )
    missing_results = {
        result.key: result.score
        for result in newsletter_evaluator(missing_category, example)["results"]
    }
    assert missing_results["decision_correct"] is True
    assert missing_results["category_correct"] is False
    assert missing_results["full_contract"] is True
