"""GLIDE study designs preserve original selections and label independence."""

from copy import deepcopy

import pytest

from echo_v2.services.guard_glide_monitor import drift
from echo_v2.services.guard_glide_quality import QualityUnit, glide_quality
from echo_v2.services.guard_glide_study_design import frozen_members, uniform_selection


def _frame(n):
    return [
        {
            "sample_id": str(i),
            "analyzer_decision": "true" if i % 3 else "false",
            "judge_decision": "true",
            "inclusion_probability": 1,
            "status": "selected",
        }
        for i in range(n)
    ]


def test_first_pilot_exactly_100_of_original_1351_census():
    frame = _frame(1351)
    before = deepcopy(frame)
    result = frozen_members(
        frame, seed=42, pilot=True, redraw_census=False, calibration=[]
    )
    assert frame == before
    assert len(result) == 1351
    assert sum(u["selected"] for u in result) == 100
    assert all(u["probability"] == 100 / 1351 for u in result)
    assert result == frozen_members(
        frame, seed=42, pilot=True, redraw_census=False, calibration=[]
    )
    assert uniform_selection(5, seed=42) == [True] * 5


def test_cannot_retroactively_convert_bernoulli_frame_into_uniform():
    frame = _frame(120)
    frame[0].update(inclusion_probability=0.3, status="not_selected")
    with pytest.raises(ValueError, match="census"):
        frozen_members(frame, seed=42, pilot=True, redraw_census=False, calibration=[])


def test_active_redraw_only_replaces_census_rows():
    frame = _frame(1200)
    frame[0].update(inclusion_probability=0.3, status="not_selected")
    frame[1].update(inclusion_probability=0.4, status="selected")
    calibration = [QualityUnit("true", "true", 0.1, True, "true")] * 100
    result = frozen_members(
        frame, seed=42, pilot=False, redraw_census=True, calibration=calibration
    )
    assert result[0]["probability"] == 0.3 and not result[0]["selected"]
    assert result[1]["probability"] == 0.4 and result[1]["selected"]
    assert len(result) == len(frame)
    assert all(0 < unit["probability"] <= 1 for unit in result)


def test_pilot_uses_glide_uniform_inference_not_bernoulli():
    frame = [
        QualityUnit(
            "true",
            "true",
            0.1,
            i < 100,
            ("false" if i % 20 == 0 else "true") if i < 100 else None,
        )
        for i in range(1000)
    ]
    result = glide_quality(frame, ("true", "false"), frame_complete=True, uniform=True)
    metric = result["analyzer"]["accuracy"]
    assert metric["available"]
    assert metric["value"] == pytest.approx(0.95)
    assert metric["ci_low"] < metric["value"] <= metric["ci_high"]
    assert "ClassicalMeanEstimator" in metric["estimator"]


def test_pilot_never_reports_exact_perfect_accuracy_from_sample():
    units = [
        QualityUnit("true", "true", 0.1, i < 100, "true" if i < 100 else None)
        for i in range(1000)
    ]
    result = glide_quality(units, ("true", "false"), frame_complete=True, uniform=True)
    metric = result["analyzer"]["accuracy"]
    assert metric["available"] is False or metric["ci_low"] < 1


def test_monitor_uses_completed_weeks_and_baseline_uncertainty():
    baseline = {
        k: {"accuracy": {"available": True, "ci_low": 0.98}}
        for k in ("analyzer", "judge")
    }
    assert not drift(baseline, [], ("true", "false"))["available"]
    weekly = [
        QualityUnit(
            "true", "false" if i % 2 else "true", 1, True, "false" if i % 5 else "true"
        )
        for i in range(500)
    ]
    result = drift(baseline, [weekly, weekly], ("true", "false"))
    assert result["available"]
    assert result["components"]["analyzer"]["drift"]
    assert result["components"]["analyzer"]["threshold"] == pytest.approx(0.04)
    weak = {
        k: {"accuracy": {"available": True, "ci_low": 0.1}}
        for k in ("analyzer", "judge")
    }
    assert not drift(weak, [weekly, weekly], ("true", "false"))["components"][
        "analyzer"
    ]["drift"]
