"""Synthetic GLIDE integration checks; no AI calls and no child data."""

import pytest

from echo_v2.services.guard_glide_quality import QualityUnit, glide_quality

CLASSES = ("alert", "no_alert", "review")


def test_census_excludes_insufficient_information():
    units = [
        QualityUnit("alert", "review", 1, True, "alert"),
        QualityUnit("no_alert", "no_alert", 1, True, "no_alert"),
        QualityUnit("alert", "review", 1, True, "insufficient_information"),
    ]
    result = glide_quality(units, CLASSES, frame_complete=True)
    assert result["analyzer"]["accuracy"]["value"] == 1
    assert result["judge"]["accuracy"]["value"] == 0.5
    assert result["insufficient_information_labels"] == 1
    assert result["analyzer"]["classes"]["review"]["recall"]["available"] is False
    assert result["sampling"]["available"] is True


def test_nonresponse_never_masquerades_as_unselected():
    units = [
        QualityUnit("alert", "review", 1, True, None),
        QualityUnit("no_alert", "no_alert", 1, True, "no_alert"),
    ]
    result = glide_quality(units, CLASSES, frame_complete=True)
    assert result["analyzer"]["accuracy"]["reason"] == "selected_labels_incomplete"
    assert result["sampling"]["reason"] == "calibration_labels_missing"


def test_unreconciled_frame_is_not_estimated():
    result = glide_quality([], CLASSES, frame_complete=False)
    assert result["analyzer"]["accuracy"]["reason"] == "incomplete_frame"


def test_glide_ipw_estimation_and_active_sampler():
    # Fixed synthetic realized Bernoulli design: exactly half of routine
    # cases sampled, census of disagreements. Both cell types have labels.
    units = [
        QualityUnit("true", "false", 1, True, "true" if i % 2 else "false")
        for i in range(40)
    ]
    units += [
        QualityUnit(
            "false",
            "false",
            0.5,
            i % 2 == 0,
            ("true" if i % 10 == 0 else "false") if i % 2 == 0 else None,
        )
        for i in range(160)
    ]
    result = glide_quality(units, ("true", "false"), frame_complete=True)
    accuracy = result["analyzer"]["accuracy"]
    assert accuracy["available"]
    assert accuracy["value"] == pytest.approx(0.74)
    assert accuracy["ci_low"] <= accuracy["value"] <= accuracy["ci_high"]
    assert "MeanEstimator" in accuracy["estimator"]
    assert result["sampling"]["method"] == "GLIDE ActiveSampler (shadow)"
    assert result["sampling"]["planning_budget"] <= len(units)
    assert len(result["sampling"]["cells"]) == 2
