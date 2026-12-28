"""Guard production quality estimation (stratified, PPI-equivalent).

Estimates Guard analyzer and judge decision quality against human ground
truth from the stratified representative human-review sample
(``guard_review_samples``), for the population defined by
``GuardReviewSamplingService.population_projection``: eligible binary
analyzer–judge pairs (latest judgment per assessment, then eligibility)
created in the estimation window AND under the current bounded
conversation-window architecture (``GUARD_BOUNDED_WINDOW_CUTOVER`` —
the default review queue and this estimator share that eligible
population; pre-cutover selections are preserved in the frame and
reported as excluded, never deleted or resampled).

Formulation
-----------

The sampling design stratifies the population into the four analyzer–judge
agreement cells with a constant inclusion probability within each cell
(TT/TF/FT at 100%, FF at the configured policy rate). Every unit's analyzer
and judge decisions are recorded in the frame (a census), while the human
label (true / false / insufficient_information) is observed only on reviewed
samples. With categorical "predictions" observed on the full population,
strata formed by the prediction cells, and constant within-cell inclusion
probability, prediction-powered inference reduces to the classical
post-stratified (stratified difference) estimator — the PPI imputation
ŷ = E[H | analyzer, judge] combined with the design-based correction is
exactly the census cell counts times the within-cell label proportions:

    N̂(component=c, H=h) = Σ_cells M(cell) · θ̂(h | cell)

where ``M(cell)`` is the exact census count and ``θ̂(h | cell)`` the label
proportion among reviewed units in the cell (constant within-cell inclusion
probability means the Horvitz–Thompson weights cancel in within-cell
proportions). Both the analyzer and the judge confusion matrices against
human ground truth are linear combinations of the same 4×3 table of
within-cell label distributions.

Binary metrics condition on determinable ground truth: units labeled
``insufficient_information`` are a label category that is never converted
to false; precision, recall, specificity, accuracy, FPR, FNR and F1 restrict
their denominators to determinable (true/false) labels. The
insufficient-information population rate is estimated and reported
separately.

Confidence intervals
--------------------

- Within-cell label proportions are modeled multinomial with a
  finite-population correction ``1 − r/M`` (r = blind reviewed labels in the
  cell, M = cell census), which jointly covers the Bernoulli selection
  (FF at the policy rate) and the non-response of not-yet-reviewed samples.
  ``r = M`` (complete review of a census cell) yields zero variance — the
  estimate is then the exact census value.
- Metric variances use the delta method over the independent per-cell
  multinomial covariances (cells are sampled independently; the three label
  categories within a cell sum to one, so their covariance is the
  multinomial one).
- Small-sample variance smoothing: the variance/covariance plug-in uses
  Jeffreys-smoothed proportions ((n+0.5)/(r+1.5), which preserves the
  simplex) so that a cell with r>0 agreeable labels never produces a
  zero-variance estimate while r < M. Point estimates stay plug-in.
- Metric 95% CIs are computed on the logit scale when the estimate is
  strictly inside (0,1) and the variance is positive (bounds stay in
  (0,1)); boundary estimates fall back to a Wald interval clamped to
  [0,1]; counts use Wald intervals clamped at 0.

Assumptions (must hold for the interval claims; surfaced with results)
-----------------------------------------------------------------------

1. The deterministic hash selection is treated as Bernoulli sampling with
   the recorded inclusion probability (the hash is uniform).
2. Reviewed units are representative of their stratum (missing-at-random
   within the cell) — required whenever review is incomplete or samples
   expired unreviewed. A partially completed FIFO review queue is NOT
   itself a representative subset without this assumption.
3. Labels are fixed unit attributes (design-based view; no measurement
   noise model for the human reviewer).
4. Blinding: labels recorded after the reviewer saw model outputs for the
   same conversation (prior exposure) are excluded from estimation as
   non-response — they never change the sampling population or any
   inclusion probability retroactively.

The estimator is pure: identical inputs produce identical outputs, no
 randomness, no I/O. The companion async service
 (``GuardQualityEstimationService`` in this module) gathers the inputs and
 never mutates anything.
"""

from __future__ import annotations

import asyncio
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from echo_v2.services.guard_judges_service import (
    _BINARY_ANALYZER_VERSION,
    _PAIRED_EVALUATIONS_CTE,
    cognitive_evaluations_cte,
)
from echo_v2.services.guard_review_sampling import (
    COGNITIVE_DECISIONS,
    COGNITIVE_LABELS,
    GUARD_BOUNDED_WINDOW_CUTOVER,
    GuardReviewSamplingService,
)
from echo_v2.services.ops_center_service import period_since

__all__ = [
    "GUARD_QUALITY_DEFAULT_PERIOD",
    "ComponentQualityEstimate",
    "ConfusionEstimate",
    "Estimate",
    "GuardQualityEstimate",
    "GuardQualityEstimationService",
    "StratumObservations",
    "estimate_guard_quality",
]

_LABELS = ("true", "false", "insufficient_information")
_TRUE = 0
_FALSE = 1
_INSUFFICIENT = 2
_Z_95 = 1.959963984540054
# Jeffreys prior weight per category for the variance smoothing only.
_SMOOTHING = 0.5
# Default estimation period. "all" reaches back to retained data, which the
# population clamp restricts to the bounded conversation-window architecture
# era — so the DEFAULT estimation population is exactly the representative
# review queue's population (everything created since
# GUARD_BOUNDED_WINDOW_CUTOVER). Every shorter period (24h/7d/30d) is
# clamped to the same cutover and can only narrow the window further.
GUARD_QUALITY_DEFAULT_PERIOD = "all"


@dataclass(frozen=True)
class StratumObservations:
    """Census and reviewed-label observations for one agreement cell.

    ``census`` is the exact eligible-pair count M for the cell in the
    estimation window. ``selected`` is the frame count of decided
    selections. ``blind_labels`` are the INITIAL (blind) label counts of
    non-exposed reviewed units used for estimation (one per unit); a
    correction submitted after the reveal never replaces the blind
    annotation. ``all_labels`` is the recorded-label ENVELOPE — every
    label recorded for the cell's reviewed units (initial AND latest),
    so a corrected unit contributes two entries; it carries no
    estimation role beyond keeping the blind observations a subset of
    the recorded labels.
    """

    analyzer_decision: bool
    judge_decision: bool
    census: int
    selected: int
    blind_labels: tuple[int, int, int]
    all_labels: tuple[int, int, int]

    def __post_init__(self) -> None:
        if self.census < 0 or self.selected < 0:
            raise ValueError("census and selected must be non-negative")
        if len(self.blind_labels) != 3 or len(self.all_labels) != 3:
            raise ValueError("label counts must have one entry per label")
        if sum(self.blind_labels) > self.census:
            raise ValueError("blind labels cannot exceed the cell census")
        if any(
            blind > every for blind, every in zip(self.blind_labels, self.all_labels)
        ):
            raise ValueError("blind labels cannot exceed all labels")


@dataclass(frozen=True)
class Estimate:
    """A point estimate with a 95% confidence interval (None = unknown)."""

    value: float | None
    ci_low: float | None
    ci_high: float | None


@dataclass(frozen=True)
class ConfusionEstimate:
    """Estimated confusion-matrix counts against human ground truth.

    Counts are over the determinable subpopulation (true/false labels);
    ``determinable`` is their estimated total.
    """

    true_positive: Estimate
    false_positive: Estimate
    false_negative: Estimate
    true_negative: Estimate
    determinable: Estimate


@dataclass(frozen=True)
class ComponentQualityEstimate:
    """Quality of one component (analyzer or judge) against human truth."""

    precision: Estimate
    recall: Estimate
    specificity: Estimate
    accuracy: Estimate
    false_positive_rate: Estimate
    false_negative_rate: Estimate
    f1: Estimate
    confusion: ConfusionEstimate
    # Raw reviewed-sample observations (no design correction, no CI):
    direct_observed_agreement: int
    direct_observed_disagreement: int
    direct_observed_insufficient: int
    binary_labels: int


@dataclass(frozen=True)
class GuardQualityEstimate:
    """Stratified quality estimate for one guard type and window."""

    analyzer: ComponentQualityEstimate
    judge: ComponentQualityEstimate
    # Population-level estimated insufficient-information count (all cells).
    insufficient_information: Estimate
    population_census: int
    blind_labels: int
    blind_binary_labels: int


@dataclass(frozen=True)
class _Cell:
    """One agreement cell prepared for estimation."""

    analyzer_decision: bool | str
    judge_decision: bool | str
    census: int
    reviewed: int  # blind labels used for estimation
    labels: tuple[int, ...]  # blind label counts
    # Jeffreys-smoothed proportions used ONLY for variances.
    smoothed: tuple[float, ...] = field(default=(0.0, 0.0, 0.0))
    fpc: float = 0.0

    @property
    def proportions(self) -> tuple[float, ...] | None:
        if self.reviewed == 0:
            return None
        r = self.reviewed
        return tuple(label / r for label in self.labels)

    def covariance(self, first: int, second: int) -> float:
        """Multinomial covariance of two label proportions (FPC-scaled)."""
        if self.reviewed == 0:
            return 0.0
        if first == second:
            p = self.smoothed[first]
            return self.fpc * p * (1.0 - p) / self.reviewed
        p, q = self.smoothed[first], self.smoothed[second]
        return -self.fpc * p * q / self.reviewed


@dataclass(frozen=True)
class _Linear:
    """A linear functional of the per-cell label proportions.

    ``constant + Σ coeff[(cell, label)] · θ̂`` — every estimated count and
    every metric numerator/denominator is such a functional, which keeps
    the delta-method variance exact and shared.
    """

    constant: float = 0.0
    coeffs: Mapping[tuple[int, int], float] = field(default_factory=dict)

    def scale(self, factor: float) -> _Linear:
        return _Linear(
            constant=self.constant * factor,
            coeffs={key: value * factor for key, value in self.coeffs.items()},
        )

    def plus(self, other: _Linear) -> _Linear:
        coeffs = dict(self.coeffs)
        for key, value in other.coeffs.items():
            coeffs[key] = coeffs.get(key, 0.0) + value
        return _Linear(constant=self.constant + other.constant, coeffs=coeffs)

    def __neg__(self) -> _Linear:
        return self.scale(-1.0)


def _cells(strata: Sequence[StratumObservations]) -> list[_Cell]:
    cells: dict[tuple[bool, bool], _Cell] = {}
    for stratum in strata:
        key = (stratum.analyzer_decision, stratum.judge_decision)
        existing = cells.get(key)
        if existing is None:
            existing = _Cell(
                analyzer_decision=key[0],
                judge_decision=key[1],
                census=0,
                reviewed=0,
                labels=(0, 0, 0),
            )
        blind = stratum.blind_labels
        # Strata arrive one per (analyzer, judge) cell in practice; summing
        # keeps the estimator robust to duplicate cells.
        labels = (
            existing.labels[0] + blind[0],
            existing.labels[1] + blind[1],
            existing.labels[2] + blind[2],
        )
        cells[key] = _Cell(
            analyzer_decision=key[0],
            judge_decision=key[1],
            census=existing.census + stratum.census,
            reviewed=existing.reviewed + sum(blind),
            labels=labels,
        )
    prepared: list[_Cell] = []
    for cell in cells.values():
        if cell.census == 0:
            continue
        r = cell.reviewed
        if r > 0:
            smoothed = (
                (cell.labels[0] + _SMOOTHING) / (r + 3.0 * _SMOOTHING),
                (cell.labels[1] + _SMOOTHING) / (r + 3.0 * _SMOOTHING),
                (cell.labels[2] + _SMOOTHING) / (r + 3.0 * _SMOOTHING),
            )
            fpc = max(0.0, 1.0 - r / cell.census)
        else:
            smoothed = (0.0, 0.0, 0.0)
            fpc = 0.0
        prepared.append(
            _Cell(
                analyzer_decision=cell.analyzer_decision,
                judge_decision=cell.judge_decision,
                census=cell.census,
                reviewed=r,
                labels=cell.labels,
                smoothed=smoothed,
                fpc=fpc,
            )
        )
    return prepared


def _linear_value(
    functional: _Linear, cells: Sequence[_Cell]
) -> tuple[float | None, dict[tuple[int, int], float]]:
    """Value + gradient of a linear functional of the cell proportions.

    Returns (None, {}) when the functional depends on an unreviewed cell
    (zero blind labels) — the no-fabrication rule: such quantities stay
    unavailable rather than being imputed.
    """
    total = functional.constant
    gradient: dict[tuple[int, int], float] = {}
    for index, cell in enumerate(cells):
        proportions = cell.proportions
        for label in range(len(cell.labels)):
            coefficient = functional.coeffs.get((index, label), 0.0)
            if coefficient == 0.0:
                continue
            if proportions is None:
                return None, {}
            total += coefficient * proportions[label]
            gradient[(index, label)] = coefficient
    return total, gradient


def _variance(
    value: float,
    gradient: Mapping[tuple[int, int], float],
    cells: Sequence[_Cell],
) -> float:
    """Delta-method variance for a function of the cell proportions.

    Cells are independent (stratified design); within a cell the three
    label proportions carry the multinomial covariance.
    """
    variance = 0.0
    for cell_index, cell in enumerate(cells):
        cell_terms = [
            (label, coefficient)
            for (index, label), coefficient in gradient.items()
            if index == cell_index
        ]
        for first_label, first_coeff in cell_terms:
            for second_label, second_coeff in cell_terms:
                variance += (
                    first_coeff
                    * second_coeff
                    * cell.covariance(first_label, second_label)
                )
    return max(0.0, variance)


def _count_estimate(functional: _Linear, cells: Sequence[_Cell]) -> Estimate:
    value, gradient = _linear_value(functional, cells)
    if value is None:
        return Estimate(None, None, None)
    if not gradient:
        return Estimate(value, value, value)
    standard_error = math.sqrt(_variance(value, gradient, cells))
    return Estimate(
        value=value,
        ci_low=max(0.0, value - _Z_95 * standard_error),
        ci_high=value + _Z_95 * standard_error,
    )


def _ratio_estimate(
    numerator: _Linear, denominator: _Linear, cells: Sequence[_Cell]
) -> Estimate:
    """Ratio of two jointly estimated linear functionals, with 95% CI.

    The delta-method variance accounts for the shared cell proportions in
    the numerator and denominator (jointly estimated quantities).
    """
    numerator_value, numerator_gradient = _linear_value(numerator, cells)
    denominator_value, denominator_gradient = _linear_value(denominator, cells)
    if numerator_value is None or denominator_value is None or denominator_value <= 0.0:
        return Estimate(None, None, None)
    value = numerator_value / denominator_value
    if value < 0.0 or value > 1.0:
        return Estimate(None, None, None)
    # Combined gradient of the ratio.
    gradient: dict[tuple[int, int], float] = {}
    keys = set(numerator_gradient) | set(denominator_gradient)
    for key in keys:
        a = numerator_gradient.get(key, 0.0)
        b = denominator_gradient.get(key, 0.0)
        gradient[key] = (a * denominator_value - numerator_value * b) / (
            denominator_value**2
        )
    standard_error = math.sqrt(_variance(value, gradient, cells))
    if standard_error == 0.0:
        return Estimate(value, value, value)
    if 0.0 < value < 1.0:
        # Logit-scale interval keeps the bounds inside (0,1).
        logit = math.log(value / (1.0 - value))
        scale = value * (1.0 - value)
        logit_error = standard_error / scale
        low = 1.0 / (1.0 + math.exp(-(logit - _Z_95 * logit_error)))
        high = 1.0 / (1.0 + math.exp(-(logit + _Z_95 * logit_error)))
        return Estimate(value, low, high)
    low = max(0.0, value - _Z_95 * standard_error)
    high = min(1.0, value + _Z_95 * standard_error)
    return Estimate(value, low, high)


def _count_functionals(
    cells: Sequence[_Cell], *, component: str, predicted: bool, human: int
) -> _Linear:
    """N̂(component decision == predicted, human label == human)."""
    coeffs: dict[tuple[int, int], float] = {}
    for index, cell in enumerate(cells):
        decision = (
            cell.analyzer_decision if component == "analyzer" else cell.judge_decision
        )
        if decision is predicted:
            coeffs[(index, human)] = coeffs.get((index, human), 0.0) + cell.census
    return _Linear(constant=0.0, coeffs=coeffs)


def _component_estimate(
    cells: Sequence[_Cell], *, component: str
) -> ComponentQualityEstimate:
    true_positive = _count_functionals(
        cells, component=component, predicted=True, human=_TRUE
    )
    false_positive = _count_functionals(
        cells, component=component, predicted=True, human=_FALSE
    )
    false_negative = _count_functionals(
        cells, component=component, predicted=False, human=_TRUE
    )
    true_negative = _count_functionals(
        cells, component=component, predicted=False, human=_FALSE
    )
    determinable_denominator = (
        true_positive.plus(false_positive).plus(false_negative).plus(true_negative)
    )
    positives = true_positive.plus(false_positive)
    actual_true = true_positive.plus(false_negative)
    actual_false = false_positive.plus(true_negative)

    direct_agreement = 0
    direct_disagreement = 0
    direct_insufficient = 0
    binary_labels = 0
    for cell in cells:
        predicted = (
            cell.analyzer_decision if component == "analyzer" else cell.judge_decision
        )
        direct_agreement += cell.labels[_TRUE if predicted else _FALSE]
        direct_disagreement += cell.labels[_FALSE if predicted else _TRUE]
        direct_insufficient += cell.labels[_INSUFFICIENT]
        binary_labels += cell.labels[_TRUE] + cell.labels[_FALSE]

    return ComponentQualityEstimate(
        precision=_ratio_estimate(true_positive, positives, cells),
        recall=_ratio_estimate(true_positive, actual_true, cells),
        specificity=_ratio_estimate(true_negative, actual_false, cells),
        accuracy=_ratio_estimate(
            true_positive.plus(true_negative), determinable_denominator, cells
        ),
        false_positive_rate=_ratio_estimate(false_positive, actual_false, cells),
        false_negative_rate=_ratio_estimate(false_negative, actual_true, cells),
        f1=_ratio_estimate(
            true_positive.scale(2.0),
            true_positive.scale(2.0).plus(false_positive).plus(false_negative),
            cells,
        ),
        confusion=ConfusionEstimate(
            true_positive=_count_estimate(true_positive, cells),
            false_positive=_count_estimate(false_positive, cells),
            false_negative=_count_estimate(false_negative, cells),
            true_negative=_count_estimate(true_negative, cells),
            determinable=_count_estimate(determinable_denominator, cells),
        ),
        direct_observed_agreement=direct_agreement,
        direct_observed_disagreement=direct_disagreement,
        direct_observed_insufficient=direct_insufficient,
        binary_labels=binary_labels,
    )


def estimate_guard_quality(
    strata: Sequence[StratumObservations],
) -> GuardQualityEstimate:
    """Estimate analyzer and judge quality from stratified observations.

    Pure and deterministic. Unreviewed cells make the quantities that
    depend on them unavailable (``None``) — never imputed.
    """
    cells = _cells(strata)
    population_census = sum(cell.census for cell in cells)
    insufficient = _Linear(
        constant=0.0,
        coeffs={
            (index, _INSUFFICIENT): float(cell.census)
            for index, cell in enumerate(cells)
        },
    )
    blind_labels = sum(sum(stratum.blind_labels) for stratum in strata)
    blind_binary = sum(
        stratum.blind_labels[_TRUE] + stratum.blind_labels[_FALSE] for stratum in strata
    )
    return GuardQualityEstimate(
        analyzer=_component_estimate(cells, component="analyzer"),
        judge=_component_estimate(cells, component="judge"),
        insufficient_information=_count_estimate(insufficient, cells),
        population_census=population_census,
        blind_labels=blind_labels,
        blind_binary_labels=blind_binary,
    )


def estimate_to_dict(estimate: Estimate) -> dict[str, Any]:
    """JSON-ready representation of an Estimate."""
    return {
        "value": estimate.value,
        "ci_low": estimate.ci_low,
        "ci_high": estimate.ci_high,
        "available": estimate.value is not None,
    }


def estimate_cognitive_quality(strata: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Post-stratified situation-level three-class quality with 95% intervals.

    Insufficient information is a fourth annotation category, not a policy
    decision. Metrics condition on determinable human labels. Unknown cells
    are never imputed, and the census correction is shared with binary PPI.
    """
    cells: list[_Cell] = []
    for row in strata:
        census = int(row["census"])
        if not census:
            continue
        labels = tuple(int(row["blind_labels"][label]) for label in COGNITIVE_LABELS)
        r = sum(labels)
        if r > census or any(n < 0 for n in labels):
            raise ValueError("invalid cognitive stratum")
        cells.append(
            _Cell(
                analyzer_decision=row["analyzer_decision"],
                judge_decision=row["judge_decision"],
                census=census,
                reviewed=r,
                labels=labels,
                smoothed=tuple(
                    (n + _SMOOTHING) / (r + len(labels) * _SMOOTHING) for n in labels
                ),
                fpc=1 - r / census if r else 0.0,
            )
        )

    def functional(predicate: Any) -> _Linear:
        return _Linear(
            coeffs={
                (i, j): float(cell.census)
                for i, cell in enumerate(cells)
                for j, truth in enumerate(COGNITIVE_LABELS)
                if predicate(cell, truth)
            }
        )

    unavailable = estimate_to_dict(Estimate(None, None, None))

    def ratio(num: _Linear, den: _Linear) -> dict[str, Any]:
        return (
            estimate_to_dict(_ratio_estimate(num, den, cells))
            if cells and all(c.reviewed for c in cells)
            else unavailable
        )

    def count(f: _Linear) -> dict[str, Any]:
        return (
            estimate_to_dict(_count_estimate(f, cells))
            if cells and all(c.reviewed for c in cells)
            else unavailable
        )

    determinable = functional(lambda c, t: t in COGNITIVE_DECISIONS)

    def component(attr: str) -> dict[str, Any]:
        classes = {}
        for label in COGNITIVE_DECISIONS:
            tp = functional(
                lambda c, t, label=label: getattr(c, attr) == label and t == label
            )
            predicted = functional(
                lambda c, t, label=label: (
                    getattr(c, attr) == label and t in COGNITIVE_DECISIONS
                )
            )
            actual = functional(lambda c, t, label=label: t == label)
            classes[label] = {
                "precision": ratio(tp, predicted),
                "recall": ratio(tp, actual),
            }
        return {
            "accuracy": ratio(
                functional(lambda c, t: getattr(c, attr) == t), determinable
            ),
            "classes": classes,
            "confusion_matrix": {
                predicted: {
                    truth: count(
                        functional(
                            lambda c, t, predicted=predicted, truth=truth: (
                                getattr(c, attr) == predicted and t == truth
                            )
                        )
                    )
                    for truth in COGNITIVE_DECISIONS
                }
                for predicted in COGNITIVE_DECISIONS
            },
        }

    return {
        "analyzer": component("analyzer_decision"),
        "judge": component("judge_decision"),
        "insufficient_information": ratio(
            functional(lambda c, t: t == "insufficient_information"),
            _Linear(constant=float(sum(c.census for c in cells))),
        ),
        "blind_labels": sum(c.reviewed for c in cells),
        "empty_cells": [
            f"{c.analyzer_decision}/{c.judge_decision}" for c in cells if not c.reviewed
        ],
    }


_GUARD_TYPES = ("security", "exposure", "newsletter")
_ASSUMPTION_PRELIMINARY = (
    "Review incomplete or permanent non-response present (pending "
    "samples, expired samples, prior-exposure-excluded labels, "
    "post-reveal corrections, or eligible evaluations the sampling "
    "frame has not yet recorded): reviewed units are assumed "
    "representative within each stratum (missing-at-random within "
    "cell). A drained review queue is not by itself a complete "
    "observation — this assumption is required for the intervals."
)
_ASSUMPTION_COMPLETE = (
    "Statistically complete: every selected sample in the window is a "
    "reviewed blind observation (no pending, expired or "
    "prior-exposure-excluded units) and the frame covers the eligible "
    "population. Estimates over fully reviewed census cells are exact "
    "(zero-width intervals)."
)
_ASSUMPTION_UNAVAILABLE = (
    "No blind human labels in the window — estimates are never fabricated."
)

# Investigation-surface events: evaluation-keyed review events (no sample)
# written when an operator opens an evaluation or validates it from the
# shared investigation panel. Representative-surface views always carry a
# sample_id, so they are never misread as prior model-output exposure.
# Exposure is evaluated against the INITIAL (blind) label event: a
# correction submitted after the reveal is non-blind by construction, so
# only the first annotation can be a blind observation.
_EXPOSURE_QUERY = """
SELECT s.id::text AS sample_id,
       EXISTS (
           SELECT 1 FROM guard_judge_review_events e
           JOIN guard_judge_evaluations j ON j.id = e.evaluation_id
           WHERE j.assessment_id = s.assessment_id
             AND e.sample_id IS NULL
             AND e.event_type IN ('snapshot_viewed', 'human_review')
             AND e.created_at < (
                 SELECT min(r.created_at) FROM guard_judge_review_events r
                 WHERE r.sample_id = s.id
                   AND r.event_type = 'representative_review'
             )
       ) AS exposed
FROM guard_review_samples s
WHERE s.id = ANY(CAST(:sample_ids AS uuid[]))
"""

# The INITIAL (blind) label per sample: the first representative_review
# event. Corrections submitted after the reveal are non-blind; the
# estimator preserves the initial blind annotation (regression
# candidates use the corrected latest label).
_INITIAL_LABEL_QUERY = """
SELECT DISTINCT ON (sample_id)
       sample_id::text AS sample_id, human_verdict, created_at
FROM guard_judge_review_events
WHERE event_type = 'representative_review'
  AND sample_id = ANY(CAST(:sample_ids AS uuid[]))
ORDER BY sample_id, created_at ASC
"""

# Frame-vs-population reconciliation: the live eligible population
# (agreement-matrix semantics — latest judgment per assessment, then
# eligibility) within the estimation window, and how many of its units
# the sampling frame has not yet recorded (sweep lag). An incomplete
# frame is never presented as a complete population.
_FRAME_RECONCILIATION_QUERY = """
SELECT count(*) AS eligible,
       count(*) FILTER (
           WHERE NOT EXISTS (
               SELECT 1 FROM guard_review_samples s WHERE s.evaluation_id = latest.id
           )
       ) AS frame_missing
FROM latest
WHERE latest.guard_type = :guard_type
  AND latest.created_at >= :population_since
  AND (CAST(:until AS timestamptz) IS NULL OR latest.created_at < :until)
  AND latest.exclusion_reason IS NULL
  AND (CAST(:analyzer_prompt_version AS text) IS NULL OR latest.analyzer_prompt_version = :analyzer_prompt_version)
  AND (CAST(:judge_prompt_version AS text) IS NULL OR latest.judge_prompt_version = :judge_prompt_version)
"""

_EXCLUDED_QUERY = """
SELECT exclusion_reason, count(*) AS count FROM (
    SELECT s.exclusion_reason, s.analyzer_prompt_version, s.judge_prompt_version,
           row_number() OVER (
               PARTITION BY s.assessment_id
               ORDER BY s.evaluation_created_at DESC, s.id DESC
           ) AS rn
    FROM guard_review_samples s
    WHERE s.guard_type = :guard_type
      AND s.evaluation_created_at >= :since
      AND s.evaluation_created_at >= :architecture_cutover
      AND (CAST(:until AS timestamptz) IS NULL
           OR s.evaluation_created_at < :until)
) ranked
WHERE ranked.rn = 1 AND ranked.exclusion_reason IS NOT NULL
  AND (CAST(:analyzer_prompt_version AS text) IS NULL OR ranked.analyzer_prompt_version = :analyzer_prompt_version)
  AND (CAST(:judge_prompt_version AS text) IS NULL OR ranked.judge_prompt_version = :judge_prompt_version)
GROUP BY exclusion_reason
"""

# Selected population units excluded by the bounded-window architecture
# restriction inside the estimation window (historical selections are
# preserved in the frame — never deleted or resampled).
_PRE_CUTOVER_QUERY = """
SELECT count(*) AS count FROM (
    SELECT s.status, s.analyzer_prompt_version, s.judge_prompt_version,
           row_number() OVER (
               PARTITION BY s.assessment_id
               ORDER BY s.evaluation_created_at DESC, s.id DESC
           ) AS rn
    FROM guard_review_samples s
    WHERE s.guard_type = :guard_type
      AND s.evaluation_created_at >= :since
      AND s.evaluation_created_at < :architecture_cutover
      AND (CAST(:until AS timestamptz) IS NULL
           OR s.evaluation_created_at < :until)
) ranked
WHERE ranked.rn = 1
  AND (CAST(:analyzer_prompt_version AS text) IS NULL OR ranked.analyzer_prompt_version = :analyzer_prompt_version)
  AND (CAST(:judge_prompt_version AS text) IS NULL OR ranked.judge_prompt_version = :judge_prompt_version)
  AND ranked.status IN ('selected', 'reviewed', 'expired')
"""

_ASSESSMENTS_QUERY = """
SELECT
    (SELECT count(*) FROM guard_simple_assessments
      WHERE created_at >= :since
        AND created_at >= :architecture_cutover
        AND (CAST(:analyzer_prompt_version AS text) IS NULL OR prompt_version = :analyzer_prompt_version)
        AND (CAST(:until AS timestamptz) IS NULL OR created_at < :until)) AS security,
    (SELECT count(*) FROM guard_exposure_assessments
      WHERE created_at >= :since
        AND created_at >= :architecture_cutover
        AND (CAST(:analyzer_prompt_version AS text) IS NULL OR prompt_version = :analyzer_prompt_version)
        AND (CAST(:until AS timestamptz) IS NULL OR created_at < :until)) AS exposure,
    (SELECT count(*) FROM guard_newsletter_assessments
      WHERE created_at >= :since
        AND created_at >= :architecture_cutover
        AND (CAST(:analyzer_prompt_version AS text) IS NULL OR prompt_version = :analyzer_prompt_version)
        AND (CAST(:until AS timestamptz) IS NULL OR created_at < :until)) AS newsletter
"""

_JUDGED_QUERY = """
SELECT j.guard_type, count(DISTINCT j.assessment_id) AS count
FROM guard_judge_evaluations j
WHERE j.judge_result IS NOT NULL
  AND j.created_at >= :since
  AND j.created_at >= :architecture_cutover
  AND (CAST(:analyzer_prompt_version AS text) IS NULL OR j.analyzer_prompt_version = :analyzer_prompt_version)
  AND (CAST(:judge_prompt_version AS text) IS NULL OR j.judge_prompt_version = :judge_prompt_version)
  AND (CAST(:until AS timestamptz) IS NULL OR j.created_at < :until)
GROUP BY j.guard_type
"""


class GuardQualityEstimationService:
    """Read-only aggregation of representative labels into quality estimates.

    Computation on read: every call re-derives the estimation population
    (``population_projection``), the prior-exposure classification and the
    coverage funnel, then runs the pure estimator. Nothing is persisted;
    no worker, queue or materialized statistics table exists.
    """

    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        sampling: GuardReviewSamplingService,
    ) -> None:
        self._session_factory = session_factory
        self._sampling = sampling

    async def estimates(
        self,
        *,
        period: str = GUARD_QUALITY_DEFAULT_PERIOD,
        guard_type: str | None = None,
        analyzer_prompt_version: str | None = None,
        judge_prompt_version: str | None = None,
        until: datetime | None = None,
    ) -> dict[str, Any]:
        if guard_type is not None and guard_type not in (*_GUARD_TYPES, "cognitive"):
            raise ValueError(f"invalid guard type: {guard_type}")
        now = datetime.now(timezone.utc)
        since = period_since(period, now)
        # The eligible population starts at the bounded conversation-window
        # architecture cutover even when the requested window reaches back
        # further: the queue, coverage and estimator share this population.
        population_since = max(since, GUARD_BOUNDED_WINDOW_CUTOVER)
        query_params = {
            "since": since,
            "until": until,
            "architecture_cutover": GUARD_BOUNDED_WINDOW_CUTOVER,
            "analyzer_prompt_version": analyzer_prompt_version,
            "judge_prompt_version": judge_prompt_version,
        }
        guard_types = [guard_type] if guard_type else list(_GUARD_TYPES)
        # Same frame maintenance the review queue performs on every read:
        # selected samples whose evaluation was deleted under retention
        # expire here too, so the estimator never counts them as pending.
        await self._sampling.expire_missing_evaluations()
        if guard_type == "cognitive":
            guard = await self._cognitive_estimate(
                since=population_since,
                until=until,
                analyzer_prompt_version=analyzer_prompt_version,
                judge_prompt_version=judge_prompt_version,
            )
            return {
                "period": period,
                "since": since.isoformat(),
                "population_since": population_since.isoformat(),
                "guard_type": guard_type,
                "analyzer_prompt_version": analyzer_prompt_version,
                "judge_prompt_version": judge_prompt_version,
                "guards": [guard],
            }
        async with self._session_factory() as session:
            assessments = (
                (await session.execute(text(_ASSESSMENTS_QUERY), query_params))
                .mappings()
                .one()
            )
            judged_rows = (
                (await session.execute(text(_JUDGED_QUERY), query_params))
                .mappings()
                .all()
            )
        judged = {row["guard_type"]: int(row["count"]) for row in judged_rows}
        guards = []
        for name in guard_types:
            guards.append(
                await self._guard_estimate(
                    guard_type=name,
                    since=since,
                    population_since=population_since,
                    until=until,
                    assessments=int(assessments[name]),
                    judged_assessments=int(judged.get(name, 0)),
                    analyzer_prompt_version=analyzer_prompt_version,
                    judge_prompt_version=judge_prompt_version,
                )
            )
        return {
            "period": period,
            "since": since.isoformat(),
            "population_since": population_since.isoformat(),
            "guard_type": guard_type,
            "analyzer_prompt_version": analyzer_prompt_version,
            "judge_prompt_version": judge_prompt_version,
            "guards": guards,
        }

    async def glide_estimates(
        self, *, period: str, guard_type: str, analyzer_prompt_version: str | None
    ) -> dict[str, Any]:
        """Read-only GLIDE view of the reconciled retained judgment population."""
        from echo_v2.services.guard_glide_quality import (
            CONFIDENCE_LEVEL,
            TARGET_HALF_WIDTH,
            QualityUnit,
            glide_quality,
        )

        if guard_type not in ("cognitive", "newsletter"):
            raise ValueError("invalid GLIDE guard type")
        now = datetime.now(timezone.utc)
        since = max(period_since(period, now), GUARD_BOUNDED_WINDOW_CUTOVER)
        classes = (
            COGNITIVE_DECISIONS if guard_type == "cognitive" else ("true", "false")
        )
        eligible, matched = await self.glide_population(
            guard_type=guard_type,
            since=since,
            analyzer_prompt_version=analyzer_prompt_version,
        )
        reviewed = [u["sample_id"] for u in matched if u["status"] == "reviewed"]
        labels = await self._initial_labels(reviewed)
        exposed = await self._exposed_sample_ids(reviewed)
        versions = {
            (
                u["analyzer_model"],
                u["analyzer_version"],
                u["analyzer_prompt_version"],
                u["judge_model"],
                u["judge_prompt_version"],
            )
            for u in matched
        }
        units = [
            QualityUnit(
                analyzer=u["analyzer_decision"],
                judge=u["judge_decision"],
                probability=(
                    float(u["inclusion_probability"])
                    if u["inclusion_probability"] is not None
                    else None
                ),
                selected=u["status"] in ("selected", "reviewed", "expired"),
                label=(
                    labels.get(u["sample_id"])
                    if u["status"] == "reviewed" and u["sample_id"] not in exposed
                    else None
                ),
            )
            for u in matched
        ]
        from echo_v2.services.guard_glide_active import GLIDE_ACTIVE_POLICY

        result = await asyncio.to_thread(
            glide_quality,
            units,
            classes,
            frame_complete=(len(matched) == len(eligible) and len(versions) <= 1),
        )
        if eligible:
            active = [
                u
                for u in matched
                if str(u.get("sampling_policy_version") or "").startswith(
                    GLIDE_ACTIVE_POLICY + ":"
                )
            ]
            result["sampling"] = {
                "available": True,
                "method": "GLIDE CostOptimalSampler (active)",
                "active_population": len(active),
                "historical_population": len(matched) - len(active),
                "expected_reviews": sum(
                    float(u["inclusion_probability"]) for u in active
                ),
                "selected_reviews": sum(
                    u["status"] in ("selected", "reviewed", "expired") for u in active
                ),
            }
        result.update(
            {
                "guard_type": guard_type,
                "period": period,
                "since": since.isoformat(),
                "eligible_population": len(eligible),
                "frame_missing": len(eligible) - len(matched),
                "mixed_versions": len(versions) > 1,
                "selected": sum(u.selected for u in units),
                "pending_or_nonblind": sum(
                    u.selected and u.label is None for u in units
                ),
                "unit": "judged situation"
                if guard_type == "cognitive"
                else "judged window",
                "confidence_level": CONFIDENCE_LEVEL,
                "target_half_width": TARGET_HALF_WIDTH,
            }
        )
        return result

    async def glide_population(
        self,
        *,
        guard_type: str,
        since: datetime,
        analyzer_prompt_version: str | None,
        until: datetime | None = None,
    ) -> tuple[dict[str, tuple[str, str]], list[dict[str, Any]]]:
        """Reconcile the exact latest eligible judgment frame before a cutoff."""
        classes = (
            COGNITIVE_DECISIONS if guard_type == "cognitive" else ("true", "false")
        )
        params = {
            "cognitive_since": since,
            "security_since": since,
            "exposure_since": since,
            "newsletter_since": since,
            "binary_analyzer_version": _BINARY_ANALYZER_VERSION,
            "guard_type": guard_type,
            "analyzer_prompt_version": analyzer_prompt_version,
        }
        if guard_type == "cognitive":
            cte = cognitive_evaluations_cte()
            analyzer_column = "analyzer_decision"
        else:
            cte = _PAIRED_EVALUATIONS_CTE
            analyzer_column = "reconciled_analyzer_decision"
        if until is not None:
            # Filter before DISTINCT ON, not after choosing the latest evaluation.
            marker = (
                "AND j.created_at >= :cognitive_since"
                if guard_type == "cognitive"
                else "ELSE :exposure_since END"
            )
            if marker not in cte:
                raise RuntimeError("GLIDE population cutoff SQL changed")
            cte = cte.replace(marker, marker + " AND j.created_at < :study_until", 1)
            params["study_until"] = until
        async with self._session_factory() as session:
            rows = (
                (
                    await session.execute(
                        text(
                            cte
                            + " SELECT l.id::text AS evaluation_id, "
                            + analyzer_column
                            + " AS analyzer_decision, l.judge_decision "
                            "FROM latest l WHERE l.guard_type = :guard_type "
                            "AND l.exclusion_reason IS NULL "
                            "AND (CAST(:analyzer_prompt_version AS text) IS NULL "
                            "OR l.analyzer_prompt_version = :analyzer_prompt_version)"
                        ),
                        params,
                    )
                )
                .mappings()
                .all()
            )
        eligible = {
            r["evaluation_id"]: (r["analyzer_decision"], r["judge_decision"])
            for r in rows
            if r["analyzer_decision"] in classes and r["judge_decision"] in classes
        }
        frame = await self._sampling.population_projection(
            guard_type=guard_type,
            since=since,
            **({"until": until} if until is not None else {}),
        )
        matched = [
            u
            for u in frame
            if u["evaluation_id"] in eligible
            and (u["analyzer_decision"], u["judge_decision"])
            == eligible[u["evaluation_id"]]
        ]
        return eligible, matched

    async def _cognitive_estimate(
        self,
        *,
        since: datetime,
        until: datetime | None,
        analyzer_prompt_version: str | None,
        judge_prompt_version: str | None,
    ) -> dict[str, Any]:
        params = {
            "cognitive_since": since,
            "until": until,
            "analyzer_version": analyzer_prompt_version,
            "judge_version": judge_prompt_version,
        }
        version_filter = """
            AND (CAST(:until AS timestamptz) IS NULL OR l.created_at < :until)
            AND (CAST(:analyzer_version AS text) IS NULL OR l.analyzer_prompt_version = :analyzer_version)
            AND (CAST(:judge_version AS text) IS NULL OR l.judge_prompt_version = :judge_version)
        """
        # Reconcile the exact retained live population, not merely the
        # newest frame rows (a newer unframed or ineligible judgment wins).
        async with self._session_factory() as session:
            rows = (
                (
                    await session.execute(
                        text(
                            cognitive_evaluations_cte()
                            + """
                SELECT l.id::text AS evaluation_id, l.assessment_id::text AS assessment_id,
                       l.analyzer_decision, l.judge_decision, l.exclusion_reason
                FROM latest l WHERE TRUE
            """
                            + version_filter
                        ),
                        params,
                    )
                )
                .mappings()
                .all()
            )
            completed = (
                (
                    await session.execute(
                        text("""
                SELECT count(*) AS batches,
                       coalesce(sum((diagnostics->>'cognitive_situation_count')::int), 0) AS situations
                FROM guard_simple_assessments
                WHERE created_at >= :cognitive_since
                  AND (CAST(:until AS timestamptz) IS NULL OR created_at < :until)
                  AND (CAST(:analyzer_version AS text) IS NULL OR prompt_version = :analyzer_version)
                  AND diagnostics->>'cognitive_status' IN ('ready', 'requires_review')
                  AND diagnostics ? 'cognitive_situation_count'
            """),
                        params,
                    )
                )
                .mappings()
                .one()
            )
        eligible = {
            r["evaluation_id"]
            for r in rows
            if r["exclusion_reason"] is None
            and r["analyzer_decision"] in COGNITIVE_DECISIONS
            and r["judge_decision"] in COGNITIVE_DECISIONS
        }
        units = await self._sampling.population_projection(
            guard_type="cognitive", since=since, until=until
        )
        units = [u for u in units if u["evaluation_id"] in eligible]
        # Scope explicitly to retained eligible situations. Historical
        # retained frame-only rows cannot be mistaken for current census.
        missing = len(eligible - {u["evaluation_id"] for u in units})
        reviewed = [u for u in units if u["status"] == "reviewed"]
        initial = await self._initial_labels([u["sample_id"] for u in reviewed])
        exposed = await self._exposed_sample_ids([u["sample_id"] for u in reviewed])
        strata: dict[tuple[str, str], dict[str, Any]] = {}
        policies: dict[tuple[str, str], set[str]] = {}
        mix: dict[tuple[str, str], int] = {}
        for u in units:
            key = (u["analyzer_decision"], u["judge_decision"])
            cell = strata.setdefault(
                key,
                {
                    "analyzer_decision": key[0],
                    "judge_decision": key[1],
                    "census": 0,
                    "selected": 0,
                    "reviewed": 0,
                    "blind_labels": dict.fromkeys(COGNITIVE_LABELS, 0),
                },
            )
            cell["census"] += 1
            cell["selected"] += int(u["status"] in ("selected", "reviewed", "expired"))
            if u["status"] == "reviewed":
                cell["reviewed"] += 1
                label = initial.get(u["sample_id"])
                if label in COGNITIVE_LABELS and u["sample_id"] not in exposed:
                    cell["blind_labels"][label] += 1
            policies.setdefault(key, set()).add(str(u["sampling_policy_version"]))
            version = (
                str(u["analyzer_prompt_version"]),
                str(u["judge_prompt_version"]),
            )
            mix[version] = mix.get(version, 0) + 1
        cells = list(strata.values())
        estimate = estimate_cognitive_quality(cells)
        blind = estimate["blind_labels"]
        mixed = ["/".join(key) for key, values in policies.items() if len(values) > 1]
        pending = sum(u["status"] == "selected" for u in units)
        expired = sum(u["status"] == "expired" for u in units)
        nonblind = len(reviewed) - blind
        blocked = bool(missing or mixed or estimate["empty_cells"] or len(mix) > 1)
        if blocked:
            # Never publish metrics for an incomplete or mixed-version census.
            unavailable = estimate_cognitive_quality([])
            estimate.update(
                {
                    k: unavailable[k]
                    for k in ("analyzer", "judge", "insufficient_information")
                }
            )
        state = (
            "unsupported"
            if mixed or len(mix) > 1
            else "unavailable"
            if not blind or blocked
            else "preliminary"
            if pending or expired or nonblind
            else "complete"
        )
        estimate.update(
            {
                "state": state,
                "assumption": (
                    "Estimates require a reconciled retained situation census, a single analyzer/judge prompt pair, "
                    "one sampling policy per cell, and a blind label in every nonempty cell. "
                    "The initial blind label is used; nonresponse requires within-stratum representativeness. "
                    "Intervals are approximate stratified multinomial delta-method intervals."
                ),
                "mixed_policy_strata": mixed,
            }
        )
        reasons: dict[str, int] = {}
        for r in rows:
            if r["evaluation_id"] not in eligible:
                reason = r["exclusion_reason"] or "invalid_policy_decision"
                reasons[reason] = reasons.get(reason, 0) + 1
        return {
            "guard_type": "cognitive",
            "coverage": {
                "assessments": int(completed["batches"]),
                "completed_situations": int(completed["situations"]),
                "enrolled_situations": len(rows),
                "judged_assessments": len(
                    {r["assessment_id"] for r in rows if r["evaluation_id"] in eligible}
                ),
                "eligible_pairs": len(units),
                "eligible_population": len(eligible),
                "frame_missing": missing,
                "selected": sum(c["selected"] for c in cells),
                "reviewed": len(reviewed),
                "pending": pending,
                "expired": expired,
                "pre_cutover_selected": 0,
                "not_selected": sum(u["status"] == "not_selected" for u in units),
                "insufficient_information_labels": sum(
                    u["human_label"] == "insufficient_information" for u in reviewed
                ),
                "corrected_labels": sum(
                    initial.get(u["sample_id"]) is not None
                    and initial[u["sample_id"]] != u["human_label"]
                    for u in reviewed
                ),
                "prior_exposure_excluded": nonblind,
                "exclusions_by_reason": reasons,
                "strata": [
                    {**c, "blind_labels": sum(c["blind_labels"].values())}
                    for c in cells
                ],
                "version_mix": [
                    {
                        "analyzer_prompt_version": a,
                        "judge_prompt_version": j,
                        "count": n,
                    }
                    for (a, j), n in sorted(mix.items())
                ],
                "sampling_policy_versions": sorted(set().union(*policies.values())),
                "state": state,
            },
            "estimate": estimate,
        }

    async def _guard_estimate(
        self,
        *,
        guard_type: str,
        since: datetime,
        population_since: datetime,
        until: datetime | None,
        assessments: int,
        judged_assessments: int,
        analyzer_prompt_version: str | None,
        judge_prompt_version: str | None,
    ) -> dict[str, Any]:
        units = await self._sampling.population_projection(
            guard_type=guard_type, since=since, until=until
        )
        if analyzer_prompt_version is not None:
            units = [
                unit
                for unit in units
                if unit["analyzer_prompt_version"] == analyzer_prompt_version
            ]
        if judge_prompt_version is not None:
            units = [
                unit
                for unit in units
                if unit["judge_prompt_version"] == judge_prompt_version
            ]
        reviewed = [
            unit
            for unit in units
            if unit["status"] == "reviewed" and unit["human_label"]
        ]
        initial_labels = await self._initial_labels(
            [unit["sample_id"] for unit in reviewed]
        )
        exposed = await self._exposed_sample_ids(
            [unit["sample_id"] for unit in reviewed]
        )
        strata: dict[tuple[bool, bool], dict[str, Any]] = {}
        version_mix: dict[tuple[str, str, str, str, str], int] = {}
        policy_versions: set[str] = set()
        cell_policies: dict[tuple[bool, bool], set[str]] = {}
        corrected_labels = 0
        for unit in units:
            analyzer = str(unit["analyzer_decision"]) == "true"
            judge = str(unit["judge_decision"]) == "true"
            key = (analyzer, judge)
            cell = strata.setdefault(
                key,
                {
                    "analyzer": analyzer,
                    "judge": judge,
                    "census": 0,
                    "selected": 0,
                    "reviewed": 0,
                    "labels": {"true": 0, "false": 0, "insufficient_information": 0},
                    "envelope": {
                        "true": 0,
                        "false": 0,
                        "insufficient_information": 0,
                    },
                    "blind_labels": {
                        "true": 0,
                        "false": 0,
                        "insufficient_information": 0,
                    },
                },
            )
            cell["census"] += 1
            if unit["status"] in ("selected", "reviewed", "expired"):
                cell["selected"] += 1
            if unit["status"] == "reviewed" and unit["human_label"]:
                label = str(unit["human_label"])
                cell["reviewed"] += 1
                cell["labels"][label] += 1
                # Estimation uses the INITIAL (blind) annotation: a
                # correction submitted after the reveal is non-blind and
                # must never silently replace the blind ground truth.
                initial = initial_labels.get(unit["sample_id"])
                if initial is not None and initial != label:
                    corrected_labels += 1
                estimation_label = initial if initial is not None else label
                # The envelope covers every label recorded for the unit
                # (initial AND latest), keeping the blind observations a
                # subset of the recorded labels.
                for recorded in {estimation_label, label}:
                    cell["envelope"][recorded] += 1
                if unit["sample_id"] not in exposed:
                    cell["blind_labels"][estimation_label] += 1
            policy = unit["sampling_policy_version"]
            if policy:
                policy_versions.add(str(policy))
                cell_policies.setdefault(key, set()).add(str(policy))
            mix_key = (
                str(unit["analyzer_model"]),
                str(unit["analyzer_prompt_version"]),
                str(unit["judge_model"] or ""),
                str(unit["judge_prompt_version"]),
                str(unit["analyzer_version"]),
            )
            version_mix[mix_key] = version_mix.get(mix_key, 0) + 1
        observations = [
            StratumObservations(
                analyzer_decision=cell["analyzer"],
                judge_decision=cell["judge"],
                census=cell["census"],
                selected=cell["selected"],
                blind_labels=(
                    cell["blind_labels"]["true"],
                    cell["blind_labels"]["false"],
                    cell["blind_labels"]["insufficient_information"],
                ),
                all_labels=(
                    cell["envelope"]["true"],
                    cell["envelope"]["false"],
                    cell["envelope"]["insufficient_information"],
                ),
            )
            for cell in strata.values()
        ]
        estimate = estimate_guard_quality(observations)
        pending = sum(1 for unit in units if unit["status"] == "selected")
        expired = sum(1 for unit in units if unit["status"] == "expired")
        blind_binary = estimate.blind_binary_labels
        blind_all = estimate.blind_labels
        reconciliation = await self._frame_reconciliation(
            guard_type,
            population_since,
            until,
            analyzer_prompt_version,
            judge_prompt_version,
        )
        frame_missing = reconciliation["frame_missing"]
        # Constant-within-stratum inclusion probability: mixed sampling
        # policies inside one stratum violate the estimator's design
        # assumption (the within-cell weights no longer cancel) — such
        # estimates are explicitly unsupported, never silently presented.
        mixed_cells = sorted(
            f"{'true' if analyzer else 'false'}/{'true' if judge else 'false'}"
            for (analyzer, judge), policies in cell_policies.items()
            if len(policies) > 1
        )
        if mixed_cells:
            state = "unsupported"
        elif blind_all == 0:
            state = "unavailable"
        elif (
            pending == 0
            and expired == 0
            and frame_missing == 0
            and len(reviewed) == blind_all
        ):
            # Statistically complete: every selected unit is a reviewed
            # blind observation, no non-response (expired or
            # prior-exposure-excluded units keep the estimate out of this
            # state) and the frame covers the eligible population.
            state = "complete"
        else:
            state = "preliminary"
        exclusions = await self._exclusion_reasons(
            guard_type, since, until, analyzer_prompt_version, judge_prompt_version
        )
        pre_cutover_selected = await self._pre_cutover_selected(
            guard_type, since, until, analyzer_prompt_version, judge_prompt_version
        )
        cells = list(strata.values())
        selected_total = sum(cell["selected"] for cell in cells)
        reviewed_total = sum(cell["reviewed"] for cell in cells)
        return {
            "guard_type": guard_type,
            "coverage": {
                "assessments": assessments,
                "judged_assessments": judged_assessments,
                "eligible_pairs": estimate.population_census,
                "eligible_population": reconciliation["eligible"],
                "frame_missing": frame_missing,
                "selected": selected_total,
                "reviewed": reviewed_total,
                "pending": pending,
                "expired": expired,
                "pre_cutover_selected": pre_cutover_selected,
                "not_selected": sum(
                    1 for unit in units if unit["status"] == "not_selected"
                ),
                "insufficient_information_labels": sum(
                    cell["labels"]["insufficient_information"] for cell in cells
                ),
                "corrected_labels": corrected_labels,
                "prior_exposure_excluded": reviewed_total - blind_all,
                "exclusions_by_reason": exclusions,
                "strata": [
                    {
                        "analyzer_decision": "true" if cell["analyzer"] else "false",
                        "judge_decision": "true" if cell["judge"] else "false",
                        "census": cell["census"],
                        "selected": cell["selected"],
                        "reviewed": cell["reviewed"],
                        "blind_labels": sum(cell["blind_labels"].values()),
                    }
                    for cell in cells
                ],
                "version_mix": [
                    {
                        "analyzer_model": mix[0],
                        "analyzer_prompt_version": mix[1],
                        "judge_model": mix[2] or None,
                        "judge_prompt_version": mix[3],
                        "analyzer_version": mix[4],
                        "count": count,
                    }
                    for mix, count in sorted(
                        version_mix.items(), key=lambda item: (-item[1], item[0])
                    )
                ],
                "sampling_policy_versions": sorted(policy_versions),
                "state": state,
            },
            "estimate": {
                "state": (
                    "unsupported"
                    if mixed_cells
                    else "unavailable"
                    if blind_all == 0
                    else "estimated"
                ),
                "assumption": {
                    "unsupported": (
                        "Mixed sampling policies inside the "
                        f"{', '.join(mixed_cells)} stratum/strata violate the "
                        "constant-within-stratum inclusion-probability "
                        "assumption — these estimates are explicitly "
                        "unsupported and are not presented. Reconcile the "
                        "policy versions (or estimate per policy window) "
                        "before relying on stratified estimates."
                    ),
                    "unavailable": _ASSUMPTION_UNAVAILABLE,
                    "preliminary": _ASSUMPTION_PRELIMINARY,
                    "complete": _ASSUMPTION_COMPLETE,
                }[state],
                "mixed_policy_strata": mixed_cells,
                "blind_labels": blind_all,
                "blind_binary_labels": blind_binary,
                "analyzer": (
                    _component_to_dict(estimate.analyzer)
                    if not mixed_cells
                    else _unavailable_component()
                ),
                "judge": (
                    _component_to_dict(estimate.judge)
                    if not mixed_cells
                    else _unavailable_component()
                ),
                "insufficient_information": (
                    estimate_to_dict(estimate.insufficient_information)
                    if not mixed_cells
                    else estimate_to_dict(Estimate(None, None, None))
                ),
            },
        }

    async def _exposed_sample_ids(self, sample_ids: list[str]) -> set[str]:
        if not sample_ids:
            return set()
        async with self._session_factory() as session:
            rows = (
                (
                    await session.execute(
                        text(_EXPOSURE_QUERY), {"sample_ids": sample_ids}
                    )
                )
                .mappings()
                .all()
            )
        return {str(row["sample_id"]) for row in rows if row["exposed"]}

    async def _initial_labels(self, sample_ids: list[str]) -> dict[str, str]:
        """The INITIAL (blind) label per sample.

        The first ``representative_review`` event is the only annotation
        that can be blind — corrections are submitted after the reveal.
        The estimator preserves it; regression candidates use the
        corrected latest label.
        """
        if not sample_ids:
            return {}
        async with self._session_factory() as session:
            rows = (
                (
                    await session.execute(
                        text(_INITIAL_LABEL_QUERY), {"sample_ids": sample_ids}
                    )
                )
                .mappings()
                .all()
            )
        return {str(row["sample_id"]): str(row["human_verdict"]) for row in rows}

    async def _frame_reconciliation(
        self,
        guard_type: str,
        population_since: datetime,
        until: datetime | None,
        analyzer_prompt_version: str | None,
        judge_prompt_version: str | None,
    ) -> dict[str, int]:
        """Live eligible population vs the sampling frame.

        The live population uses the agreement-matrix semantics (latest
        judgment per assessment, then eligibility) over the estimation
        window; ``frame_missing`` counts its units the sampling frame has
        not yet recorded (sweep lag). An incomplete frame is never
        presented as a complete population — the reconciliation is
        reported with the coverage. Beyond evaluation retention the
        frame is a documented superset of the live population (deleted
        evaluations keep their frame rows), so the two counts may
        legitimately diverge there.
        """
        since_params = {
            "security_since": population_since,
            "exposure_since": population_since,
            "newsletter_since": population_since,
            "binary_analyzer_version": _BINARY_ANALYZER_VERSION,
            "guard_type": guard_type,
            "population_since": population_since,
            "until": until,
            "analyzer_prompt_version": analyzer_prompt_version,
            "judge_prompt_version": judge_prompt_version,
        }
        async with self._session_factory() as session:
            row = (
                (
                    await session.execute(
                        text(_PAIRED_EVALUATIONS_CTE + _FRAME_RECONCILIATION_QUERY),
                        since_params,
                    )
                )
                .mappings()
                .one()
            )
        return {
            "eligible": int(row["eligible"]),
            "frame_missing": int(row["frame_missing"]),
        }

    async def _exclusion_reasons(
        self,
        guard_type: str,
        since: datetime,
        until: datetime | None,
        analyzer_prompt_version: str | None,
        judge_prompt_version: str | None,
    ) -> dict[str, int]:
        async with self._session_factory() as session:
            rows = (
                (
                    await session.execute(
                        text(_EXCLUDED_QUERY),
                        {
                            "guard_type": guard_type,
                            "since": since,
                            "until": until,
                            "analyzer_prompt_version": analyzer_prompt_version,
                            "judge_prompt_version": judge_prompt_version,
                            "architecture_cutover": GUARD_BOUNDED_WINDOW_CUTOVER,
                        },
                    )
                )
                .mappings()
                .all()
            )
        return {str(row["exclusion_reason"]): int(row["count"]) for row in rows}

    async def _pre_cutover_selected(
        self,
        guard_type: str,
        since: datetime,
        until: datetime | None,
        analyzer_prompt_version: str | None,
        judge_prompt_version: str | None,
    ) -> int:
        """Selected units inside the window but excluded by the
        architecture restriction (preserved in the frame, reported —
        never deleted or resampled)."""
        async with self._session_factory() as session:
            count = (
                await session.execute(
                    text(_PRE_CUTOVER_QUERY),
                    {
                        "guard_type": guard_type,
                        "since": since,
                        "until": until,
                        "analyzer_prompt_version": analyzer_prompt_version,
                        "judge_prompt_version": judge_prompt_version,
                        "architecture_cutover": GUARD_BOUNDED_WINDOW_CUTOVER,
                    },
                )
            ).scalar_one()
        return int(count)


def _component_to_dict(component: ComponentQualityEstimate) -> dict[str, Any]:
    return {
        "precision": estimate_to_dict(component.precision),
        "recall": estimate_to_dict(component.recall),
        "specificity": estimate_to_dict(component.specificity),
        "accuracy": estimate_to_dict(component.accuracy),
        "false_positive_rate": estimate_to_dict(component.false_positive_rate),
        "false_negative_rate": estimate_to_dict(component.false_negative_rate),
        "f1": estimate_to_dict(component.f1),
        "confusion_matrix": {
            "true_positive": estimate_to_dict(component.confusion.true_positive),
            "false_positive": estimate_to_dict(component.confusion.false_positive),
            "false_negative": estimate_to_dict(component.confusion.false_negative),
            "true_negative": estimate_to_dict(component.confusion.true_negative),
            "determinable": estimate_to_dict(component.confusion.determinable),
        },
        "direct_observed": {
            "agreement": component.direct_observed_agreement,
            "disagreement": component.direct_observed_disagreement,
            "insufficient": component.direct_observed_insufficient,
            "binary_labels": component.binary_labels,
        },
    }


def _unavailable_component() -> dict[str, Any]:
    empty = estimate_to_dict(Estimate(None, None, None))

    def _empty_confusion() -> dict[str, Any]:
        return {
            "true_positive": empty,
            "false_positive": empty,
            "false_negative": empty,
            "true_negative": empty,
            "determinable": empty,
        }

    return {
        "precision": empty,
        "recall": empty,
        "specificity": empty,
        "accuracy": empty,
        "false_positive_rate": empty,
        "false_negative_rate": empty,
        "f1": empty,
        "confusion_matrix": _empty_confusion(),
        "direct_observed": {
            "agreement": 0,
            "disagreement": 0,
            "insufficient": 0,
            "binary_labels": 0,
        },
    }
