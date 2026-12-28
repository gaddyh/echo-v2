"""Public GLIDE cost sampler: no cutoff, no custom draws, real propensities."""

import pytest

from echo_v2.services.guard_glide_active import active_draw
from echo_v2.services.guard_glide_quality import QualityUnit


def test_glide_active_keeps_complete_frame_and_uses_calibration() -> None:
    pairs = [("no_alert", "no_alert")] * 500 + [("alert", "review")] * 100
    calibration = [
        QualityUnit("no_alert", "no_alert", 1.0, True, "no_alert") for _ in range(100)
    ] + [QualityUnit("alert", "review", 1.0, True, "alert") for _ in range(20)]
    draws = active_draw(pairs, calibration, random_seed=7)
    assert draws == active_draw(pairs, calibration, random_seed=7)
    assert len(draws) == len(pairs)
    assert all(0 < draw.probability <= 1 for draw in draws)
    assert all(draw.selected for draw in draws if draw.probability == 1)
    assert draws[0].probability < draws[-1].probability
    assert any(not draw.selected for draw in draws)
    assert any(draw.selected for draw in draws)
    assert [d.probability for d in draws] == pytest.approx(
        [d.probability for d in active_draw(pairs, calibration, random_seed=8)]
    )


def test_cold_start_and_small_cohort_have_valid_probabilities() -> None:
    assert active_draw([], [], random_seed=0) == []
    for n in (1, 8, 100):
        draws = active_draw([("true", "false")] * n, [], random_seed=42)
        assert len(draws) == n
        assert all(0 < d.probability <= 1 for d in draws)
        assert all(d.selected for d in draws if d.probability == 1)


def test_invalid_sampler_result_never_enters_frame(monkeypatch) -> None:
    import numpy as np
    from glide.samplers import CostOptimalSampler

    monkeypatch.setattr(
        CostOptimalSampler,
        "sample",
        lambda *args, **kwargs: (np.array([0.0]), np.array([np.nan])),
    )
    with pytest.raises(ValueError, match="truncated or invalid"):
        active_draw([("true", "false")], [], random_seed=42)
