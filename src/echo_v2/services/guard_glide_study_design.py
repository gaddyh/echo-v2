"""Independent GLIDE study sampling, without modifying the audit frame."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from echo_v2.services.guard_glide_active import active_draw
from echo_v2.services.guard_glide_quality import QualityUnit

PILOT_COUNT = 100
_SELECTED = ("selected", "reviewed", "expired")


def uniform_selection(population: int, *, seed: int) -> list[bool]:
    import numpy as np
    from glide.samplers import UniformSampler

    if population < 1:
        return []
    if population <= PILOT_COUNT:
        return [True] * population
    selected = UniformSampler().sample(
        np.zeros(population), n_samples=PILOT_COUNT, random_seed=seed
    )
    return [bool(x) for x in selected]


def frozen_members(
    rows: Sequence[dict[str, Any]],
    *,
    seed: int,
    pilot: bool,
    redraw_census: bool,
    calibration: Sequence[QualityUnit],
) -> list[dict[str, Any]]:
    """New design only on original census rows, never on prior Bernoulli draws."""
    census_indexes = [
        i
        for i, row in enumerate(rows)
        if row["inclusion_probability"] == 1 and row["status"] in _SELECTED
    ]
    if pilot and len(census_indexes) != len(rows):
        raise ValueError("independent uniform study requires original census")
    if pilot:
        selected = uniform_selection(len(rows), seed=seed)
        probabilities = [sum(selected) / len(rows)] * len(rows) if rows else []
    else:
        selected = [row["status"] in _SELECTED for row in rows]
        probabilities = [float(row["inclusion_probability"]) for row in rows]
        if redraw_census and census_indexes:
            draws = active_draw(
                [
                    (rows[i]["analyzer_decision"], rows[i]["judge_decision"])
                    for i in census_indexes
                ],
                calibration,
                random_seed=seed,
            )
            for i, draw in zip(census_indexes, draws, strict=True):
                selected[i], probabilities[i] = draw.selected, draw.probability
    return [
        {
            "sample_id": row["sample_id"],
            "analyzer": row["analyzer_decision"],
            "judge": row["judge_decision"],
            "selected": pick,
            "probability": pi,
        }
        for row, pick, pi in zip(rows, selected, probabilities, strict=True)
    ]
