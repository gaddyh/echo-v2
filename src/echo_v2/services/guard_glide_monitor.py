"""Sequential GLIDE drift monitoring against a frozen, independent baseline."""

from __future__ import annotations

import math
from collections.abc import Sequence
from typing import Any

from echo_v2.services.guard_glide_quality import QualityUnit

DROP = 0.02
BASELINE_CONFIDENCE = 0.975
# Split the remaining alpha between the two pre-specified sequences.
SEQUENCE_CONFIDENCE = 0.9875


def drift(
    baseline: dict[str, Any],
    weeks: Sequence[Sequence[QualityUnit]],
    classes: tuple[str, ...],
) -> dict[str, Any]:
    """Monitor equal-weight completed weeks, not the rolling population.

    An unconditional human-determinate error is a lower bound on conditional
    error (the target). This avoids unreliable denominator extrapolation
    when insufficient-information labels are common. Baseline uncertainty
    and both anytime-valid asymptotic sequences have separate alpha budgets.
    """
    import numpy as np
    from glide.monitors import AsymptoticActivePPRM, AsymptoticIPWClassicalRM

    if not weeks:
        return {"available": False, "reason": "waiting_for_next_completed_study"}
    if any(
        not week
        or any(
            u.probability is None
            or not 0 < u.probability <= 1
            or u.selected != (u.label is not None)
            or (not u.selected and u.probability == 1)
            for u in week
        )
        for week in weeks
    ):
        return {"available": False, "reason": "incomplete_monitoring_frame"}

    units = [u for week in weeks for u in week]
    pi = np.array([u.probability for u in units], dtype=float)
    batches = np.array([i for i, week in enumerate(weeks) for _ in week])
    proxies = np.array([float(u.analyzer != u.judge) for u in units])
    result: dict[str, Any] = {"available": False, "weeks": len(weeks), "components": {}}
    for component in ("analyzer", "judge"):
        accuracy = baseline.get(component, {}).get("accuracy", {})
        if not accuracy.get("available"):
            result["components"][component] = {
                "available": False,
                "reason": "baseline_unavailable",
            }
            continue
        threshold = 1 - float(accuracy["ci_low"]) + DROP
        y = np.array(
            [
                math.nan
                if u.label is None
                else float(u.label in classes and getattr(u, component) != u.label)
                for u in units
            ]
        )
        lower_bounds: dict[str, float] = {}
        for active in (False, True):
            try:
                if active:
                    monitor = AsymptoticActivePPRM().detect(
                        y,
                        proxies,
                        pi,
                        batches,
                        higher_is_better=False,
                        threshold=threshold,
                        confidence_level=SEQUENCE_CONFIDENCE,
                        power_tuning=False,
                        tightest_at_batch=1,
                    )
                else:
                    monitor = AsymptoticIPWClassicalRM().detect(
                        y,
                        pi,
                        batches,
                        higher_is_better=False,
                        threshold=threshold,
                        confidence_level=SEQUENCE_CONFIDENCE,
                        tightest_at_batch=1,
                    )
                bound = float(monitor.confidence_bounds[-1])
                if math.isfinite(bound):
                    lower_bounds[monitor.monitor_name] = max(0.0, bound)
            except (ValueError, ZeroDivisionError, OverflowError):
                continue
        if not lower_bounds:
            result["components"][component] = {
                "available": False,
                "reason": "glide_monitor_insufficient_variation",
            }
            continue
        lower = max(lower_bounds.values())
        result["components"][component] = {
            "available": True,
            "drift": lower >= threshold,
            "error_lower_bound": lower,
            "baseline_error_upper_bound": threshold - DROP,
            "threshold": threshold,
            "monitors": list(lower_bounds),
        }
        result["available"] = True
    return result
