"""GLIDE-only inference and prospective review planning for Guard.

The production frame owns sampling probabilities and blind human labels.
Never pass non-response to GLIDE as if it were a random non-selection.
Agreement is a proxy, never ground truth. No conversation content is used.
"""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

CONFIDENCE_LEVEL = 0.95
TARGET_HALF_WIDTH = 0.05
_INSUFFICIENT = "insufficient_information"


@dataclass(frozen=True)
class QualityUnit:
    analyzer: str
    judge: str
    probability: float | None
    selected: bool
    label: str | None


def _unavailable(reason: str) -> dict[str, Any]:
    return {"available": False, "reason": reason}


def _estimate_ratio(
    units: Sequence[QualityUnit],
    component: str,
    classes: tuple[str, ...],
    category: str | None = None,
    metric: str = "accuracy",
) -> dict[str, Any]:
    """Ratio of two GLIDE-estimated means with Bonferroni marginal intervals.

    For accuracy the denominator is determinable human labels. Precision
    and recall use their conventional class-specific denominators.
    A fully observed finite population is a census, not a statistical estimate.
    """
    import numpy as np
    from glide.estimators import ASIMeanEstimator, IPWClassicalMeanEstimator

    if not units:
        return _unavailable("empty_population")
    if any(u.selected and u.label is None for u in units):
        return _unavailable("selected_labels_incomplete")
    if any(
        u.probability is None
        or not 0 < u.probability <= 1
        or (u.probability == 1 and not u.selected)
        or (not u.selected and u.label is not None)
        or (u.label is not None and u.label not in (*classes, _INSUFFICIENT))
        for u in units
    ):
        return _unavailable("invalid_sampling_frame")

    def indicators(pred: str, truth: str) -> tuple[float, float]:
        valid = truth in classes
        if metric == "precision":
            return float(valid and pred == truth == category), float(
                valid and pred == category
            )
        if metric == "recall":
            return float(valid and pred == truth == category), float(
                valid and truth == category
            )
        return float(valid and pred == truth), float(valid)

    observed = [
        indicators(getattr(u, component), u.label)
        if u.label is not None
        else (math.nan, math.nan)
        for u in units
    ]
    proxies = [
        indicators(
            getattr(u, component),
            u.judge if component == "analyzer" else u.analyzer,
        )
        for u in units
    ]
    if all(u.label is not None for u in units):
        num, den = (sum(v[j] for v in observed) for j in range(2))
        if not den:
            return _unavailable("zero_denominator")
        return {
            "available": True,
            "value": num / den,
            "ci_low": num / den,
            "ci_high": num / den,
            "estimator": "Exact finite census",
        }

    if sum(u.label is not None for u in units) < 2:
        return _unavailable("insufficient_blind_labels")

    pi = np.array([u.probability for u in units], dtype=float)

    def estimate_mean(index: int) -> tuple[float, float, float, str]:
        y = np.array([v[index] for v in observed], dtype=float)
        proxy = np.array([v[index] for v in proxies], dtype=float)
        if np.unique(proxy).size > 1:
            try:
                result = ASIMeanEstimator().estimate(
                    y, proxy, pi, confidence_level=0.975, power_tuning=False
                )
            except (ValueError, ZeroDivisionError, OverflowError):
                result = IPWClassicalMeanEstimator().estimate(
                    y, pi, confidence_level=0.975
                )
        else:
            result = IPWClassicalMeanEstimator().estimate(y, pi, confidence_level=0.975)
        ci = result.confidence_interval
        return (
            float(ci.mean),
            float(ci.lower_bound),
            float(ci.upper_bound),
            str(result.estimator_name),
        )

    try:
        num, lo_n, hi_n, mn = estimate_mean(0)
        den, lo_d, hi_d, md = estimate_mean(1)
    except (ValueError, ZeroDivisionError, OverflowError):
        return _unavailable("glide_estimator_unsupported")
    if not all(math.isfinite(x) for x in (num, den, lo_n, hi_n, lo_d, hi_d)):
        return _unavailable("nonfinite_glide_result")
    if den <= 0 or not 0 <= num / den <= 1:
        return _unavailable("invalid_ratio")
    value = num / den
    # Conservative simultaneous interval for ratio of two means; never
    # publish a degenerate interval from a non-census rare/constant sample.
    low = max(0.0, lo_n) / min(1.0, hi_d) if hi_d > 0 else 0.0
    high = min(1.0, max(0.0, hi_n) / lo_d) if lo_d > 0 else 1.0
    low = min(value, max(0.0, low))
    high = max(value, min(1.0, high))
    if high <= low:
        return _unavailable("degenerate_interval")
    return {
        "available": True,
        "value": value,
        "ci_low": low,
        "ci_high": high,
        "estimator": f"{mn} + {md}",
    }


def _sampling_plan(units: Sequence[QualityUnit]) -> dict[str, Any]:
    """Shadow plan for a future cohort with the same agreement distribution.

    Calibrate the proxy residual RMSE by agreement cell from first blind
    labels. Jeffreys smoothing keeps sparse/zero-error cells nonzero.
    A normal-approximation budget is a planning heuristic, not a CI.
    GLIDE chooses the actual simulated allocation; a cutoff is explicitly
    reported, and no historical sampling decision is rewritten.
    """
    import numpy as np
    from glide.samplers import ActiveSampler

    grouped: dict[tuple[str, str], list[QualityUnit]] = defaultdict(list)
    for unit in units:
        grouped[(unit.analyzer, unit.judge)].append(unit)
    if not grouped:
        return _unavailable("empty_population")
    scores: dict[tuple[str, str], float] = {}
    determinable = 0.0
    for key, members in grouped.items():
        labels = [u.label for u in members if u.label is not None]
        if not labels:
            # Cold start: no learned reliability signal in this cell.
            return _unavailable("calibration_labels_missing")
        agreement = float(key[0] == key[1])
        errors = sum(
            1.0
            if label == _INSUFFICIENT
            else max(
                (float(label == key[0]) - agreement) ** 2,
                (float(label == key[1]) - agreement) ** 2,
            )
            for label in labels
        )
        scores[key] = math.sqrt((errors + 0.5) / (len(labels) + 1.0))
        determinable += len(members) * (
            (sum(label != _INSUFFICIENT for label in labels) + 0.5)
            / (len(labels) + 1.0)
        )
    uncertainty = np.array([scores[(u.analyzer, u.judge)] for u in units], dtype=float)
    n = len(units)
    # Initial planning approximation (not a stopping guarantee). Account
    # for finite population and display only a prospective sample count.
    conditional_margin = TARGET_HALF_WIDTH * determinable / n
    raw = (1.959963984540054 * float(uncertainty.mean()) / conditional_margin) ** 2
    budget = min(n, max(1, math.ceil(raw / (1 + raw / n))))
    try:
        pi, xi = ActiveSampler().sample(uncertainty, budget, random_seed=42)
    except (ValueError, RuntimeError, ArithmeticError):
        return _unavailable("glide_sampler_unsupported")
    if not np.all(np.isfinite(pi)):
        return _unavailable("nonfinite_glide_sampling_probability")
    cells = []
    for key, members in sorted(grouped.items()):
        indexes = [i for i, u in enumerate(units) if (u.analyzer, u.judge) == key]
        cells.append(
            {
                "analyzer": key[0],
                "judge": key[1],
                "population": len(members),
                "uncertainty": scores[key],
                "planned_probability": float(np.mean(pi[indexes])),
                "simulated_selected": int(np.sum(xi[indexes] == 1)),
            }
        )
    return {
        "available": True,
        "method": "GLIDE ActiveSampler (shadow)",
        "planning_budget": budget,
        "simulated_selected": int(np.sum(xi == 1)),
        "cutoff_excluded": int(np.sum(np.isnan(xi))),
        "cells": cells,
    }


def glide_quality(
    units: Sequence[QualityUnit], classes: tuple[str, ...], *, frame_complete: bool
) -> dict[str, Any]:
    if not frame_complete:
        return {
            "population": len(units),
            "blind_labels": sum(u.label is not None for u in units),
            "analyzer": {"accuracy": _unavailable("incomplete_frame")},
            "judge": {"accuracy": _unavailable("incomplete_frame")},
            "sampling": _unavailable("incomplete_frame"),
        }
    answer: dict[str, Any] = {
        "population": len(units),
        "blind_labels": sum(u.label is not None for u in units),
        "insufficient_information_labels": sum(u.label == _INSUFFICIENT for u in units),
        "sampling": _sampling_plan(units),
    }
    for component in ("analyzer", "judge"):
        answer[component] = {
            "accuracy": _estimate_ratio(units, component, classes),
            "classes": {
                category: {
                    metric: _estimate_ratio(units, component, classes, category, metric)
                    for metric in ("precision", "recall")
                }
                for category in classes
            },
        }
    return answer
