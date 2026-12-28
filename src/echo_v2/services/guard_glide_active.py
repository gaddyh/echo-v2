"""Public GLIDE sampler adapter for prospective, non-truncated Bernoulli draws.

The target is a planning margin, not a claimed achieved interval. Only
GLIDE draws selections; the cost ratio is a tuning knob, not a real price.
The hard cap covers every possible draw. Historical labels are calibration
only; no synthetic calibration value is used as an observed human label.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass

from echo_v2.services.guard_glide_quality import (
    TARGET_HALF_WIDTH,
    QualityUnit,
)

GLIDE_ACTIVE_POLICY = "glide-cost-optimal-v1"


@dataclass(frozen=True)
class ActiveDraw:
    probability: float
    selected: bool


def active_draw(
    pairs: Sequence[tuple[str, str]],
    calibration: Sequence[QualityUnit],
    *,
    random_seed: int,
) -> list[ActiveDraw]:
    """Draw using GLIDE with positive probabilities for the entire frame.

    Calibrate residual RMSE by agreement cell using earlier blind labels.
    No labels -> conservative maximum residual, not an invented verdict.
    Choose a GLIDE cost ratio by a residual-variance planning calculation.
    The returned draw, including the actual probabilities, comes solely
    from GLIDE's public CostOptimalSampler. Neither reroll based on the
    selected count nor discard any part of the frame.
    """
    import numpy as np
    from glide.samplers import CostOptimalSampler

    if not pairs:
        return []
    n = len(pairs)
    by_cell: dict[tuple[str, str], list[str]] = {}
    for unit in calibration:
        if unit.label is not None:
            by_cell.setdefault((unit.analyzer, unit.judge), []).append(unit.label)

    scores: dict[tuple[str, str], float] = {}
    determinate = 0.0
    for pair in pairs:
        labels = by_cell.get(pair, [])
        if pair not in scores:
            proxy = float(pair[0] == pair[1])
            errors = sum(
                1.0
                if label == "insufficient_information"
                else max((float(label == member) - proxy) ** 2 for member in pair)
                for label in labels
            )
            scores[pair] = (
                math.sqrt((errors + 0.5) / (len(labels) + 1.0)) if labels else 1.0
            )
        determinate += (
            sum(label != "insufficient_information" for label in labels) + 0.5
        ) / (len(labels) + 1.0)
    uncertainty = np.asarray([scores[pair] for pair in pairs], dtype=float)
    # Both numerator and denominator of the conditional accuracy can vary.
    # Conservative planning margin; observed GLIDE intervals decide if the
    # target was achieved. This does not promise finite-sample coverage.
    margin = TARGET_HALF_WIDTH * determinate / n / 2.0
    variance_target = (margin / 2.241402727604947) ** 2
    # For a bounded binary indicator, the two endpoints give an upper
    # bound on sample variance (ddof=1). This is a design benchmark for
    # GLIDE's cost optimizer only, never a human annotation or estimate.
    sampler = CostOptimalSampler().fit(np.array([0.0, 1.0]))

    def trial(log_ratio: float) -> tuple[list[ActiveDraw], float]:
        ratio = 10.0**log_ratio
        pi, xi = sampler.sample(
            uncertainty,
            y_true_cost=1.0,
            y_proxy_cost=ratio,
            max_cost=2.0 * n * (1.0 + ratio) + 1.0,
            random_seed=random_seed,
        )
        if (
            len(pi) != n
            or len(xi) != n
            or not np.all(np.isfinite(pi))
            or not np.all((pi > 0) & (pi <= 1))
            or not np.all((xi == 0) | (xi == 1))
            or np.any((pi == 1) & (xi != 1))
        ):
            raise ValueError("GLIDE returned a truncated or invalid sampling frame")
        variance = float(np.sum(uncertainty**2 * (1.0 / pi - 1.0))) / n**2
        return [
            ActiveDraw(float(p), bool(x)) for p, x in zip(pi, xi, strict=True)
        ], variance

    # Search only on probabilities, NEVER on the realized selections.
    # The high-cost trial is also GLIDE, and must be a feasible design.
    low, high = -12.0, 12.0
    best, variance = trial(high)
    if variance > variance_target:
        raise ValueError("GLIDE could not reach the planning margin")
    for _ in range(30):
        middle = (low + high) / 2.0
        draws, variance = trial(middle)
        if variance <= variance_target:
            high, best = middle, draws
        else:
            low = middle
    return best
