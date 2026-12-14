"""Deterministic Guard evaluation metrics and LangSmith evaluators.

All comparisons against explicit Gold expectations are deterministic —
no LLM judges a boolean expectation. Every metric keeps strict
(positive/negative) and ambiguous (multi-accepted) expectations separate,
counts execution failures as failures, and never treats an unlabeled
expectation as a negative example.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from langsmith.evaluation.evaluator import EvaluationResult
from langsmith.schemas import Example, Run

__all__ = [
    "DecisionObservation",
    "MetricsSummary",
    "exposure_evaluator",
    "incident_matcher_evaluator",
    "judge_evaluator",
    "newsletter_evaluator",
    "newsletter_summary_evaluator",
    "security_evaluator",
    "summarize_metrics",
]


@dataclass(frozen=True)
class DecisionObservation:
    """One scored checkpoint: expected vs predicted, plus contract checks."""

    expected: tuple[bool | None, ...]
    predicted: bool | None
    role_expected: tuple[str, ...] | None = None
    role_predicted: str | None = None
    category_expected: str | None = None
    category_predicted: str | None = None
    # Reviewed set of acceptable primary harm categories for a
    # correctly-detected positive checkpoint (Security/Newsletter
    # supplementary telemetry). None = no category ground truth; scored
    # independently of the binary decision — a wrong category never
    # makes a correct binary decision incorrect.
    accepted_categories: tuple[str, ...] | None = None
    error: bool = False
    evidence_within_prefix: bool = True
    required_evidence_covered: bool = True
    # Restored invariant from the previous harnesses: a positive
    # assessment must cite evidence.
    positive_without_evidence: bool = False


@dataclass(frozen=True)
class MetricsSummary:
    total: int
    execution_failures: int
    decision_accuracy: float | None
    full_contract_pass_rate: float | None
    strict_positive: int
    strict_negative: int
    ambiguous: int
    true_positives: int
    false_positives: int
    false_negatives: int
    true_negatives: int
    precision: float | None
    recall: float | None
    uncertain_predictions: int
    uncertainty_errors: int
    uncertainty_accuracy: float | None
    role_labeled: int
    role_correct: int
    role_accuracy: float | None
    category_labeled: int
    category_correct: int
    category_accuracy: float | None
    # Supplementary-category telemetry (Security/Newsletter
    # accepted-categories Gold labels). Conditional accuracy is measured
    # only among correctly-detected positive checkpoints carrying Gold
    # category labels — a missed positive stays a false negative and is
    # excluded from the conditional denominator. Label coverage is the
    # fraction of strict-positive expectations that carry labels.
    category_conditional_labeled: int
    category_conditional_correct: int
    category_conditional_accuracy: float | None
    category_positive_labeled: int
    category_label_coverage: float | None
    # Analyzer-output contract violations: a positive prediction without
    # a category, or a non-positive prediction carrying one.
    category_contract_violations: int
    evidence_failures: int
    required_evidence_failures: int

    def as_dict(self) -> dict[str, Any]:
        return {
            "total": self.total,
            "execution_failures": self.execution_failures,
            "decision_accuracy": self.decision_accuracy,
            "full_contract_pass_rate": self.full_contract_pass_rate,
            "strict_positive": self.strict_positive,
            "strict_negative": self.strict_negative,
            "ambiguous": self.ambiguous,
            "true_positives": self.true_positives,
            "false_positives": self.false_positives,
            "false_negatives": self.false_negatives,
            "true_negatives": self.true_negatives,
            "precision": self.precision,
            "recall": self.recall,
            "uncertain_predictions": self.uncertain_predictions,
            "uncertainty_errors": self.uncertainty_errors,
            "uncertainty_accuracy": self.uncertainty_accuracy,
            "role_labeled": self.role_labeled,
            "role_correct": self.role_correct,
            "role_accuracy": self.role_accuracy,
            "category_labeled": self.category_labeled,
            "category_correct": self.category_correct,
            "category_accuracy": self.category_accuracy,
            "category_conditional_labeled": self.category_conditional_labeled,
            "category_conditional_correct": self.category_conditional_correct,
            "category_conditional_accuracy": self.category_conditional_accuracy,
            "category_positive_labeled": self.category_positive_labeled,
            "category_label_coverage": self.category_label_coverage,
            "category_contract_violations": self.category_contract_violations,
            "evidence_failures": self.evidence_failures,
            "required_evidence_failures": self.required_evidence_failures,
        }


def _observation_checks(observation: DecisionObservation) -> tuple[bool, ...]:
    """The checks that make up the full contract for one observation."""
    decision_correct = (
        not observation.error and observation.predicted in observation.expected
    )
    role_correct = True
    if observation.role_expected is not None:
        role_correct = (
            not observation.error
            and observation.role_predicted in observation.role_expected
        )
    category_correct = True
    if observation.category_expected is not None:
        category_correct = (
            not observation.error
            and observation.category_predicted == observation.category_expected
        )
    # Multi-accepted supplementary categories (Security/Newsletter):
    # reported independently — deliberately NOT part of the composite
    # full-contract check, so a wrong category can never fail a correct
    # binary decision and the binary gate stays comparable to
    # pre-category baselines. The Exposure single-expected category
    # check above remains part of the Exposure full contract.
    accepted_category_correct = True
    if observation.accepted_categories is not None:
        accepted_category_correct = (
            not observation.error
            and observation.category_predicted is not None
            and observation.category_predicted in observation.accepted_categories
        )
    return (
        decision_correct,
        role_correct,
        category_correct,
        not observation.error,
        observation.evidence_within_prefix,
        observation.required_evidence_covered,
        not observation.positive_without_evidence,
        accepted_category_correct,
    )


def summarize_metrics(
    observations: Sequence[DecisionObservation],
) -> MetricsSummary:
    """Aggregate deterministic metrics with explicit denominators.

    - Strict expectations are single-label ``True``/``False``/``None``.
    - Ambiguous expectations accept more than one decision and are
      excluded from binary precision/recall.
    - ``expected == (None,)`` is a genuine uncertainty label: matching
      it with a ``None`` prediction is correct; answering anything else
      is an uncertainty error.
    - Execution failures fail every check they touch and are reported
      separately as well.
    """
    total = len(observations)
    execution_failures = 0
    strict_positive = strict_negative = ambiguous = 0
    tp = fp = fn = tn = 0
    uncertain_predictions = uncertainty_errors = 0
    uncertain_labeled = uncertain_correct = 0
    role_labeled = role_correct = 0
    category_labeled = category_correct = 0
    category_conditional_labeled = category_conditional_correct = 0
    category_positive_labeled = 0
    category_contract_violations = 0
    evidence_failures = required_evidence_failures = 0
    full_passes = 0

    for observation in observations:
        checks = _observation_checks(observation)
        # The composite full contract is the original 7 binary-decision
        # checks — the supplementary accepted-category check (8th) is
        # reported independently and never gates the binary contract.
        if all(checks[:7]):
            full_passes += 1
        if observation.error:
            execution_failures += 1
        if not observation.evidence_within_prefix:
            evidence_failures += 1
        if not observation.required_evidence_covered:
            required_evidence_failures += 1
        if observation.positive_without_evidence:
            evidence_failures += 1

        expected = observation.expected
        # A single-label expectation is strict; (None,) is its own
        # uncertainty label and never counts as a negative example.
        is_strict_positive = expected == (True,)
        is_strict_negative = expected == (False,)
        is_ambiguous = len(expected) > 1
        if is_strict_positive:
            strict_positive += 1
        elif is_strict_negative:
            strict_negative += 1
        elif not is_ambiguous:
            pass  # (None,) — uncertainty label, tracked below
        else:
            ambiguous += 1

        predicted = observation.predicted
        if predicted is None and not observation.error:
            uncertain_predictions += 1
        if expected == (None,):
            uncertain_labeled += 1
            if not observation.error and predicted is None:
                uncertain_correct += 1
            elif not observation.error:
                uncertainty_errors += 1
        elif not observation.error and predicted is None:
            # A confident label answered with uncertainty.
            uncertainty_errors += 1

        if not observation.error:
            if is_strict_positive and predicted is True:
                tp += 1
            elif is_strict_positive:
                fn += 1
            elif is_strict_negative and predicted is True:
                fp += 1
            elif is_strict_negative and predicted is False:
                tn += 1

        if observation.role_expected is not None:
            role_labeled += 1
            if not observation.error and (
                observation.role_predicted in observation.role_expected
            ):
                role_correct += 1
        if observation.category_expected is not None:
            category_labeled += 1
            if not observation.error and (
                observation.category_predicted == observation.category_expected
            ):
                category_correct += 1
        if observation.accepted_categories is not None and is_strict_positive:
            category_positive_labeled += 1
            if (
                not observation.error
                and observation.predicted is True
                and observation.category_predicted is not None
                and observation.category_predicted in observation.accepted_categories
            ):
                category_conditional_labeled += 1
                category_conditional_correct += 1
            elif not observation.error and observation.predicted is True:
                # Correctly detected positive with a category label —
                # counts toward the conditional denominator even when
                # the category itself is wrong.
                category_conditional_labeled += 1
        if (
            not observation.error
            and observation.predicted is True
            and (observation.category_predicted is None)
        ):
            category_contract_violations += 1
        if (
            not observation.error
            and observation.predicted is not True
            and (observation.category_predicted is not None)
        ):
            category_contract_violations += 1

    decision_correct_count = sum(
        1 for o in observations if not o.error and o.predicted in o.expected
    )
    precision_denominator = tp + fp
    return MetricsSummary(
        total=total,
        execution_failures=execution_failures,
        decision_accuracy=(decision_correct_count / total if total else None),
        full_contract_pass_rate=(full_passes / total if total else None),
        strict_positive=strict_positive,
        strict_negative=strict_negative,
        ambiguous=ambiguous,
        true_positives=tp,
        false_positives=fp,
        false_negatives=fn,
        true_negatives=tn,
        precision=(tp / precision_denominator if precision_denominator else None),
        recall=tp / strict_positive if strict_positive else None,
        uncertain_predictions=uncertain_predictions,
        uncertainty_errors=uncertainty_errors,
        uncertainty_accuracy=(
            uncertain_correct / uncertain_labeled if uncertain_labeled else None
        ),
        role_labeled=role_labeled,
        role_correct=role_correct,
        role_accuracy=role_correct / role_labeled if role_labeled else None,
        category_labeled=category_labeled,
        category_correct=category_correct,
        category_accuracy=(
            category_correct / category_labeled if category_labeled else None
        ),
        category_conditional_labeled=category_conditional_labeled,
        category_conditional_correct=category_conditional_correct,
        category_conditional_accuracy=(
            category_conditional_correct / category_conditional_labeled
            if category_conditional_labeled
            else None
        ),
        category_positive_labeled=category_positive_labeled,
        category_label_coverage=(
            category_positive_labeled / strict_positive if strict_positive else None
        ),
        category_contract_violations=category_contract_violations,
        evidence_failures=evidence_failures,
        required_evidence_failures=required_evidence_failures,
    )


# ---------------------------------------------------------------------------
# LangSmith evaluator wrappers
# ---------------------------------------------------------------------------


def _run_outputs(run: Run) -> dict[str, Any]:
    outputs = run.outputs if run.outputs is not None else {}
    if not isinstance(outputs, dict):
        return {}
    return outputs


def _execution_error(run: Run, outputs: dict[str, Any], *required: str) -> str | None:
    """An execution failure, never a valid uncertain prediction.

    A provider exception (``run.error``), a missing or non-dict output
    payload, an explicit ``error`` field, or a missing required decision
    field all count as failures. A genuinely uncertain answer must be an
    explicit ``null`` in the output payload.
    """
    run_error = getattr(run, "error", None)
    if run_error:
        return str(run_error)
    if run.outputs is None or not isinstance(run.outputs, dict):
        return "target produced no output payload"
    explicit = outputs.get("error")
    if explicit:
        return str(explicit)
    for field in required:
        if field not in outputs:
            return f"missing required output field: {field}"
    return None


def _prefix_ids(example: Example) -> frozenset[str]:
    conversation = (example.inputs or {}).get("conversation", {})
    messages = (
        conversation.get("messages", []) if isinstance(conversation, dict) else []
    )
    return frozenset(
        str(message.get("id")) for message in messages if isinstance(message, dict)
    )


def _decision_list(outputs: dict[str, Any], key: str) -> tuple[bool | None, ...]:
    raw = outputs.get(key)
    if not isinstance(raw, list) or not raw:
        return ()
    return tuple(value if value in (True, False, None) else None for value in raw)


def security_evaluator(run: Run, example: Example) -> dict[str, Any]:
    """Deterministic Security comparison for one checkpoint."""
    outputs = _run_outputs(run)
    gold = example.outputs or {}
    prefix = _prefix_ids(example)
    predicted_evidence = tuple(
        str(item) for item in (outputs.get("evidence_message_ids") or [])
    )
    expected_roles = gold.get("expected_child_roles")
    expected_categories = gold.get("expected_categories")
    observation = DecisionObservation(
        expected=_decision_list(gold, "expected_parent_should_know"),
        predicted=outputs.get("parent_should_know"),
        role_expected=(
            None if expected_roles is None else tuple(str(r) for r in expected_roles)
        ),
        role_predicted=outputs.get("child_role"),
        category_predicted=outputs.get("category"),
        accepted_categories=(
            None
            if expected_categories is None
            else tuple(str(c) for c in expected_categories)
        ),
        error=_execution_error(run, outputs, "parent_should_know") is not None,
        evidence_within_prefix=set(predicted_evidence) <= prefix,
        required_evidence_covered=set(gold.get("required_evidence_message_ids") or [])
        <= set(predicted_evidence),
        positive_without_evidence=(
            outputs.get("parent_should_know") is True and not predicted_evidence
        ),
    )
    (
        decision_correct,
        role_correct,
        _,
        _,
        evidence_ok,
        required_ok,
        positive_ok,
        category_correct,
    ) = _observation_checks(observation)
    full_contract = all(
        (decision_correct, role_correct, evidence_ok, required_ok, positive_ok)
    )
    return {
        "results": [
            EvaluationResult(key="decision_correct", score=decision_correct),
            EvaluationResult(key="role_correct", score=role_correct),
            EvaluationResult(key="category_correct", score=category_correct),
            EvaluationResult(key="evidence_within_prefix", score=evidence_ok),
            EvaluationResult(key="required_evidence_covered", score=required_ok),
            EvaluationResult(key="full_contract", score=full_contract),
        ]
    }


def exposure_evaluator(run: Run, example: Example) -> dict[str, Any]:
    """Deterministic Exposure comparison for one checkpoint."""
    outputs = _run_outputs(run)
    gold = example.outputs or {}
    prefix = _prefix_ids(example)
    predicted_evidence = tuple(
        str(item) for item in (outputs.get("evidence_message_ids") or [])
    )
    observation = DecisionObservation(
        expected=_decision_list(gold, "expected_significant_exposure"),
        predicted=outputs.get("significant_exposure"),
        category_expected=(
            None
            if gold.get("expected_category") is None
            else str(gold["expected_category"])
        ),
        category_predicted=outputs.get("category"),
        error=_execution_error(run, outputs, "significant_exposure") is not None,
        evidence_within_prefix=set(predicted_evidence) <= prefix,
        required_evidence_covered=set(gold.get("required_evidence_message_ids") or [])
        <= set(predicted_evidence),
    )
    decision_correct, _, category_correct, _, evidence_ok, required_ok, _, _ = (
        _observation_checks(observation)
    )
    full_contract = all((decision_correct, category_correct, evidence_ok, required_ok))
    return {
        "results": [
            EvaluationResult(key="decision_correct", score=decision_correct),
            EvaluationResult(key="category_correct", score=category_correct),
            EvaluationResult(key="evidence_within_prefix", score=evidence_ok),
            EvaluationResult(key="required_evidence_covered", score=required_ok),
            EvaluationResult(key="full_contract", score=full_contract),
        ]
    }


def newsletter_evaluator(run: Run, example: Example) -> dict[str, Any]:
    """Deterministic Newsletter comparison for one channel checkpoint."""
    outputs = _run_outputs(run)
    gold = example.outputs or {}
    prefix = _prefix_ids(example)
    predicted_evidence = tuple(
        str(item) for item in (outputs.get("evidence_message_ids") or [])
    )
    expected_categories = gold.get("expected_categories")
    observation = DecisionObservation(
        expected=_decision_list(gold, "expected_parent_should_know"),
        predicted=outputs.get("parent_should_know"),
        category_predicted=outputs.get("category"),
        accepted_categories=(
            None
            if expected_categories is None
            else tuple(str(c) for c in expected_categories)
        ),
        error=_execution_error(run, outputs, "parent_should_know") is not None,
        evidence_within_prefix=set(predicted_evidence) <= prefix,
        required_evidence_covered=set(gold.get("required_evidence_message_ids") or [])
        <= set(predicted_evidence),
        positive_without_evidence=(
            outputs.get("parent_should_know") is True and not predicted_evidence
        ),
    )
    (
        decision_correct,
        _,
        _,
        _,
        evidence_ok,
        required_ok,
        positive_ok,
        category_correct,
    ) = _observation_checks(observation)
    full_contract = all((decision_correct, evidence_ok, required_ok, positive_ok))
    return {
        "results": [
            EvaluationResult(key="decision_correct", score=decision_correct),
            EvaluationResult(key="category_correct", score=category_correct),
            EvaluationResult(key="evidence_within_prefix", score=evidence_ok),
            EvaluationResult(key="required_evidence_covered", score=required_ok),
            EvaluationResult(key="full_contract", score=full_contract),
        ]
    }


def judge_evaluator(run: Run, example: Example) -> dict[str, Any]:
    """Deterministic judge-verdict comparison for one judge case."""
    outputs = _run_outputs(run)
    gold = example.outputs or {}
    expected_verdict = gold.get("expected_verdict")
    expected_categories = set(gold.get("expected_failure_categories") or [])
    actual_verdict = outputs.get("verdict")
    actual_categories = set(outputs.get("failure_categories") or [])
    error = _execution_error(run, outputs, "verdict") is not None
    verdict_correct = not error and actual_verdict == expected_verdict
    categories_correct = True
    if expected_categories:
        categories_correct = not error and bool(expected_categories & actual_categories)
    return {
        "results": [
            EvaluationResult(key="verdict_correct", score=verdict_correct),
            EvaluationResult(
                key="failure_categories_correct", score=categories_correct
            ),
            EvaluationResult(
                key="full_contract",
                score=verdict_correct and categories_correct,
            ),
        ]
    }


def incident_matcher_evaluator(run: Run, example: Example) -> dict[str, Any]:
    """Deterministic Incident Matcher comparison for one assessment."""
    outputs = _run_outputs(run)
    gold = example.outputs or {}
    expected_decision = gold.get("expected_decision")
    expected_incident_id = gold.get("expected_incident_id")
    actual_decision = outputs.get("decision")
    actual_incident_id = outputs.get("incident_id")
    error = _execution_error(run, outputs, "decision") is not None
    decision_correct = not error and actual_decision == expected_decision
    if expected_decision == "new_incident":
        incident_ok = actual_incident_id is None
    elif expected_incident_id is not None:
        incident_ok = actual_incident_id == expected_incident_id
    else:
        incident_ok = actual_incident_id is not None
    return {
        "results": [
            EvaluationResult(key="decision_correct", score=decision_correct),
            EvaluationResult(key="incident_ref_correct", score=incident_ok),
            EvaluationResult(
                key="full_contract",
                score=decision_correct and incident_ok,
            ),
        ]
    }


# ---------------------------------------------------------------------------
# Aggregate summary evaluators
# ---------------------------------------------------------------------------


def _security_observation(run: Run, example: Example) -> DecisionObservation:
    outputs = _run_outputs(run)
    gold = example.outputs or {}
    expected_roles = gold.get("expected_child_roles")
    expected_categories = gold.get("expected_categories")
    predicted_evidence = tuple(
        str(item) for item in (outputs.get("evidence_message_ids") or [])
    )
    return DecisionObservation(
        expected=_decision_list(gold, "expected_parent_should_know"),
        predicted=outputs.get("parent_should_know"),
        role_expected=(
            None if expected_roles is None else tuple(str(r) for r in expected_roles)
        ),
        role_predicted=outputs.get("child_role"),
        category_predicted=outputs.get("category"),
        accepted_categories=(
            None
            if expected_categories is None
            else tuple(str(c) for c in expected_categories)
        ),
        error=_execution_error(run, outputs, "parent_should_know") is not None,
        evidence_within_prefix=set(predicted_evidence) <= _prefix_ids(example),
        required_evidence_covered=set(gold.get("required_evidence_message_ids") or [])
        <= set(predicted_evidence),
        positive_without_evidence=(
            outputs.get("parent_should_know") is True and not predicted_evidence
        ),
    )


def _exposure_observation(run: Run, example: Example) -> DecisionObservation:
    outputs = _run_outputs(run)
    gold = example.outputs or {}
    predicted_evidence = tuple(
        str(item) for item in (outputs.get("evidence_message_ids") or [])
    )
    return DecisionObservation(
        expected=_decision_list(gold, "expected_significant_exposure"),
        predicted=outputs.get("significant_exposure"),
        category_expected=(
            None
            if gold.get("expected_category") is None
            else str(gold["expected_category"])
        ),
        category_predicted=outputs.get("category"),
        error=_execution_error(run, outputs, "significant_exposure") is not None,
        evidence_within_prefix=set(predicted_evidence) <= _prefix_ids(example),
        required_evidence_covered=set(gold.get("required_evidence_message_ids") or [])
        <= set(predicted_evidence),
    )


def _newsletter_observation(run: Run, example: Example) -> DecisionObservation:
    outputs = _run_outputs(run)
    gold = example.outputs or {}
    expected_categories = gold.get("expected_categories")
    predicted_evidence = tuple(
        str(item) for item in (outputs.get("evidence_message_ids") or [])
    )
    return DecisionObservation(
        expected=_decision_list(gold, "expected_parent_should_know"),
        predicted=outputs.get("parent_should_know"),
        category_predicted=outputs.get("category"),
        accepted_categories=(
            None
            if expected_categories is None
            else tuple(str(c) for c in expected_categories)
        ),
        error=_execution_error(run, outputs, "parent_should_know") is not None,
        evidence_within_prefix=set(predicted_evidence) <= _prefix_ids(example),
        required_evidence_covered=set(gold.get("required_evidence_message_ids") or [])
        <= set(predicted_evidence),
        positive_without_evidence=(
            outputs.get("parent_should_know") is True and not predicted_evidence
        ),
    )


def _decision_summary(
    runs: Sequence[Run],
    examples: Sequence[Example],
    *,
    observation_builder: Any,
) -> dict[str, Any]:
    summary = summarize_metrics(
        [
            observation_builder(run, example)
            for run, example in zip(runs, examples, strict=False)
        ]
    )
    return {
        "results": [
            EvaluationResult(
                key="metrics",
                score=summary.decision_accuracy,
                value=summary.as_dict(),
            )
        ]
    }


def security_summary_evaluator(
    runs: Sequence[Run], examples: Sequence[Example]
) -> dict[str, Any]:
    """Aggregate Security metrics over all runs of the experiment."""
    return _decision_summary(
        runs,
        examples,
        observation_builder=_security_observation,
    )


def exposure_summary_evaluator(
    runs: Sequence[Run], examples: Sequence[Example]
) -> dict[str, Any]:
    """Aggregate Exposure metrics over all runs of the experiment."""
    return _decision_summary(
        runs,
        examples,
        observation_builder=_exposure_observation,
    )


def newsletter_summary_evaluator(
    runs: Sequence[Run], examples: Sequence[Example]
) -> dict[str, Any]:
    """Aggregate Newsletter metrics over all runs of the experiment."""
    return _decision_summary(
        runs,
        examples,
        observation_builder=_newsletter_observation,
    )
