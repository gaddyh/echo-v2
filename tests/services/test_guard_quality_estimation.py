"""Stratified (PPI-equivalent) quality estimator — pure function tests.

Synthetic populations with fully known human ground truth verify:
point estimates, exact recovery under complete review, no-fabrication
rules, and repeated-sampling interval coverage under the documented
assumptions (hash selection as Bernoulli, MAR within stratum).
"""

from __future__ import annotations

import math
import random
from collections.abc import Sequence

from echo_v2.services.guard_quality_estimation import (
    Estimate,
    StratumObservations,
    estimate_guard_quality,
)


def _stratum(
    analyzer: bool,
    judge: bool,
    census: int,
    blind_labels: tuple[int, int, int],
) -> StratumObservations:
    return StratumObservations(
        analyzer_decision=analyzer,
        judge_decision=judge,
        census=census,
        selected=census,
        blind_labels=blind_labels,
        all_labels=blind_labels,
    )


def _population(
    cells: Sequence[tuple[bool, bool, int, tuple[int, int, int]]],
) -> list[StratumObservations]:
    return [_stratum(a, j, m, labels) for a, j, m, labels in cells]


def _value(estimate: Estimate) -> float:
    assert estimate.value is not None
    return estimate.value


def test_exact_recovery_when_fully_reviewed() -> None:
    # Complete review of every cell: point estimates are the exact census
    # values and the intervals collapse (zero sampling variance).
    strata = _population(
        [
            (True, True, 10, (8, 2, 0)),
            (True, False, 5, (1, 4, 0)),
            (False, True, 4, (2, 2, 0)),
            (False, False, 40, (3, 35, 2)),
        ]
    )
    result = estimate_guard_quality(strata)
    analyzer = result.analyzer
    # Analyzer confusion: A=T,H=T = 8+1 = 9; A=T,H=F = 2+4 = 6;
    # A=F,H=T = 2+3 = 5; A=F,H=F = 2+35 = 37.
    assert _value(analyzer.confusion.true_positive) == 9.0
    assert _value(analyzer.confusion.false_positive) == 6.0
    assert _value(analyzer.confusion.false_negative) == 5.0
    assert _value(analyzer.confusion.true_negative) == 37.0
    # precision = 9/15; recall = 9/14; specificity = 37/43;
    # accuracy = 46/57; FPR = 6/43; FNR = 5/14.
    assert math.isclose(_value(analyzer.precision), 9 / 15)
    assert math.isclose(_value(analyzer.recall), 9 / 14)
    assert math.isclose(_value(analyzer.specificity), 37 / 43)
    assert math.isclose(_value(analyzer.accuracy), 46 / 57)
    assert math.isclose(_value(analyzer.false_positive_rate), 6 / 43)
    assert math.isclose(_value(analyzer.false_negative_rate), 5 / 14)
    assert math.isclose(_value(analyzer.f1), 2 * 9 / (2 * 9 + 6 + 5))
    # Judge confusion: J=T,H=T = 8+2 = 10; J=T,H=F = 2+2 = 4;
    # J=F,H=T = 1+3 = 4; J=F,H=F = 4+35 = 39.
    assert _value(result.judge.confusion.true_positive) == 10.0
    assert _value(result.judge.confusion.false_positive) == 4.0
    assert _value(result.judge.confusion.false_negative) == 4.0
    assert _value(result.judge.confusion.true_negative) == 39.0
    assert math.isclose(_value(result.judge.precision), 10 / 14)
    assert math.isclose(_value(result.judge.recall), 10 / 14)
    # Zero-variance complete review: intervals collapse to the point.
    for estimate in (
        analyzer.precision,
        analyzer.recall,
        result.judge.precision,
    ):
        assert estimate.ci_low == _value(estimate)
        assert estimate.ci_high == _value(estimate)
    assert result.population_census == 59
    assert result.blind_binary_labels == 57
    assert result.blind_labels == 59
    assert math.isclose(_value(result.insufficient_information), 2.0)


def test_insufficient_information_is_never_false() -> None:
    # Insufficient-information labels are a third category: binary metrics
    # condition on determinable ground truth instead of counting them as
    # negatives.
    strata = _population(
        [
            (True, True, 10, (6, 1, 3)),
            (True, False, 0, (0, 0, 0)),
            (False, True, 0, (0, 0, 0)),
            (False, False, 10, (1, 5, 4)),
        ]
    )
    result = estimate_guard_quality(strata)
    analyzer = result.analyzer
    # A=T: determinable = 7 (6 true + 1 false); precision = 6/7.
    assert math.isclose(_value(analyzer.precision), 6 / 7)
    # H=T determinable = 6 + 1 = 7; recall = 6/7.
    assert math.isclose(_value(analyzer.recall), 6 / 7)
    # H=F determinable = 1 + 5 = 6; FPR = 1/6; specificity = 5/6.
    assert math.isclose(_value(analyzer.false_positive_rate), 1 / 6)
    assert math.isclose(_value(analyzer.specificity), 5 / 6)
    assert analyzer.direct_observed_insufficient == 7
    assert math.isclose(_value(result.insufficient_information), 7.0)


def test_unreviewed_cell_blocks_only_dependent_metrics() -> None:
    # The FF cell is unreviewed: metrics whose linear functionals touch it
    # are unavailable; precision (analyzer=true cells only) stays available.
    strata = _population(
        [
            (True, True, 12, (10, 2, 0)),
            (True, False, 3, (1, 2, 0)),
            (False, True, 4, (2, 2, 0)),
            (False, False, 400, (0, 0, 0)),
        ]
    )
    result = estimate_guard_quality(strata)
    analyzer = result.analyzer
    # precision = (10+1)/(12+1+2+2+... ) — A=T determinable = 15; true = 11.
    assert math.isclose(_value(analyzer.precision), 11 / 15)
    # recall needs the FF cell (H=T over all cells) → unavailable.
    assert analyzer.recall.value is None
    assert analyzer.recall.ci_low is None
    assert analyzer.recall.ci_high is None
    assert analyzer.accuracy.value is None
    assert analyzer.confusion.false_negative.value is None
    assert analyzer.confusion.true_negative.value is None
    # Judge precision touches cells (T,T) and (F,T) — available.
    assert math.isclose(_value(result.judge.precision), 12 / 16)
    # Judge recall needs FF → unavailable.
    assert result.judge.recall.value is None


def test_zero_labels_make_everything_unavailable() -> None:
    strata = _population(
        [
            (True, True, 5, (0, 0, 0)),
            (False, False, 50, (0, 0, 0)),
        ]
    )
    result = estimate_guard_quality(strata)
    assert result.analyzer.precision.value is None
    assert result.judge.recall.value is None
    assert result.insufficient_information.value is None
    assert result.blind_binary_labels == 0
    assert result.population_census == 55


def test_partial_review_widens_intervals() -> None:
    full = _population([(True, True, 40, (30, 10, 0)), (False, False, 40, (5, 35, 0))])
    partial = _population(
        [(True, True, 40, (15, 5, 0)), (False, False, 40, (2, 14, 0))]
    )
    full_result = estimate_guard_quality(full)
    partial_result = estimate_guard_quality(partial)
    # Same point estimates in expectation, but the partially reviewed
    # cells carry positive uncertainty.
    full_width = full_result.analyzer.precision.ci_high - (
        full_result.analyzer.precision.ci_low or 0.0
    )
    partial_width = partial_result.analyzer.precision.ci_high - (
        partial_result.analyzer.precision.ci_low or 0.0
    )
    assert full_width == 0.0
    assert partial_width > 0.0
    assert _value(partial_result.analyzer.precision) == 45 / 60


def test_boundary_estimate_keeps_positive_uncertainty() -> None:
    # All blind binary labels agree, but the cell is incompletely
    # reviewed: the Jeffreys-smoothed variance must stay positive so the
    # interval never collapses to a fabricated certain 1.0.
    strata = _population([(True, True, 30, (10, 0, 0)), (False, False, 30, (0, 10, 0))])
    result = estimate_guard_quality(strata)
    precision = result.analyzer.precision
    assert _value(precision) == 1.0
    assert precision.ci_low is not None and precision.ci_low < 1.0
    assert precision.ci_high == 1.0


def test_invalid_stratum_observations_rejected() -> None:
    import pytest

    with pytest.raises(ValueError):
        StratumObservations(
            analyzer_decision=True,
            judge_decision=True,
            census=2,
            selected=2,
            blind_labels=(3, 0, 0),
            all_labels=(3, 0, 0),
        )  # labels exceed census
    with pytest.raises(ValueError):
        StratumObservations(
            analyzer_decision=True,
            judge_decision=True,
            census=10,
            selected=5,
            blind_labels=(4, 0, 0),
            all_labels=(3, 0, 0),
        )  # blind exceeds all


def _sample_labels(
    rng: random.Random, counts: tuple[int, int, int], r: int
) -> tuple[int, int, int]:
    """Simple-random-sample r labels from a cell's full label counts."""
    pool: list[int] = []
    for label, count in enumerate(counts):
        pool.extend([label] * count)
    drawn = rng.sample(pool, r)
    return (drawn.count(0), drawn.count(1), drawn.count(2))


def test_simulation_recovers_true_metrics_on_average() -> None:
    # A systematically biased judge (and correlated analyzer–judge errors)
    # cannot bias the human-truth estimates: within-cell label proportions
    # are what the estimator uses, and the census marginals are exact.
    rng = random.Random(20261214)
    cells: list[tuple[bool, bool, int, tuple[int, int, int]]] = [
        (True, True, 60, (30, 20, 10)),
        (True, False, 40, (10, 25, 5)),
        (False, True, 30, (5, 20, 5)),
        (False, False, 170, (10, 150, 10)),
    ]
    truth = estimate_guard_quality(_population(cells))
    true_precision = _value(truth.analyzer.precision)
    true_recall = _value(truth.analyzer.recall)
    review_sizes = {
        (True, True): 30,
        (True, False): 20,
        (False, True): 15,
        (False, False): 60,
    }
    precision_sum = 0.0
    recall_sum = 0.0
    trials = 0
    for _ in range(600):
        strata = []
        for analyzer, judge, census, counts in cells:
            r = review_sizes[(analyzer, judge)]
            strata.append(
                _stratum(analyzer, judge, census, _sample_labels(rng, counts, r))
            )
        estimate = estimate_guard_quality(strata)
        if estimate.analyzer.precision.value is None:
            continue
        precision_sum += _value(estimate.analyzer.precision)
        recall_sum += _value(estimate.analyzer.recall)
        trials += 1
    assert trials == 600
    # The mean of repeated partial-review estimates centers on the truth
    # (design-based unbiasedness of the stratified estimator).
    assert abs(precision_sum / trials - true_precision) < 0.01
    assert abs(recall_sum / trials - true_recall) < 0.01


def test_interval_coverage_simulation() -> None:
    # Repeated sampling under the stated assumptions: the 95% intervals
    # must cover the true population metric near the nominal level.
    rng = random.Random(20261215)
    cells: list[tuple[bool, bool, int, tuple[int, int, int]]] = [
        (True, True, 80, (40, 30, 10)),
        (True, False, 50, (15, 30, 5)),
        (False, True, 40, (10, 25, 5)),
        (False, False, 230, (20, 200, 10)),
    ]
    truth = estimate_guard_quality(_population(cells))
    true_precision = _value(truth.analyzer.precision)
    true_recall = _value(truth.analyzer.recall)
    review_sizes = {
        (True, True): 40,
        (True, False): 25,
        (False, True): 20,
        (False, False): 70,
    }
    covered_precision = 0
    covered_recall = 0
    trials = 4000
    for _ in range(trials):
        strata = []
        for analyzer, judge, census, counts in cells:
            r = review_sizes[(analyzer, judge)]
            strata.append(
                _stratum(analyzer, judge, census, _sample_labels(rng, counts, r))
            )
        estimate = estimate_guard_quality(strata)
        precision = estimate.analyzer.precision
        recall = estimate.analyzer.recall
        assert precision.value is not None and recall.value is not None
        assert precision.ci_low is not None and precision.ci_high is not None
        assert recall.ci_low is not None and recall.ci_high is not None
        if precision.ci_low <= true_precision <= precision.ci_high:
            covered_precision += 1
        if recall.ci_low <= true_recall <= recall.ci_high:
            covered_recall += 1
    # Coverage tolerance: 95% ± 3.5 percentage points at 4000 trials
    # (binomial SE of the coverage estimate ≈ 0.34%).
    assert 0.915 <= covered_precision / trials <= 0.985, covered_precision / trials
    assert 0.915 <= covered_recall / trials <= 0.985, covered_recall / trials


def test_direct_observed_counts_and_helpers() -> None:
    strata = _population(
        [
            (True, True, 10, (7, 2, 1)),
            (False, False, 10, (1, 8, 1)),
        ]
    )
    result = estimate_guard_quality(strata)
    analyzer = result.analyzer
    assert analyzer.direct_observed_agreement == 15  # 7 true + 8 false
    assert analyzer.direct_observed_disagreement == 3  # 2 + 1
    assert analyzer.binary_labels == 18
    judge = result.judge
    assert judge.direct_observed_agreement == 15
    assert judge.direct_observed_disagreement == 3


def test_component_estimate_symmetry() -> None:
    # The judge estimate of the same decision variable mirrors the
    # analyzer estimate when the judge agrees with the analyzer on every
    # unit (perfect-judge control).
    strata = _population(
        [
            (True, True, 20, (12, 8, 0)),
            (False, False, 30, (4, 26, 0)),
        ]
    )
    result = estimate_guard_quality(strata)
    assert _value(result.analyzer.precision) == _value(result.judge.precision)
    assert _value(result.analyzer.recall) == _value(result.judge.recall)
    assert _value(result.analyzer.confusion.true_positive) == _value(
        result.judge.confusion.true_positive
    )
