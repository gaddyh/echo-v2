"""Offline tests of the shared Cognitive representative review contract."""

import json
from itertools import product

import pytest

from echo_v2.evals.feedback_candidates import (
    InvestigationRejection,
    resolve_representative_ground_truth,
)
from echo_v2.services.guard_quality_estimation import estimate_cognitive_quality
from echo_v2.services.guard_review_sampling import (
    COGNITIVE_DECISIONS,
    COGNITIVE_LABELS,
    GuardReviewSamplingPolicy,
    _blind_cognitive_input,
)


def cell(a, j, n, counts):
    return {
        "analyzer_decision": a,
        "judge_decision": j,
        "census": n,
        "blind_labels": dict(zip(COGNITIVE_LABELS, counts, strict=True)),
    }


def test_cognitive_policy_all_nine_cells():
    policy = GuardReviewSamplingPolicy(ff_rate=0.05)
    for a, j in product(COGNITIVE_DECISIONS, repeat=2):
        assert policy.inclusion_probability(analyzer_decision=a, judge_decision=j) == (
            0.05 if a == j == "no_alert" else 1
        )
    assert "nn=0.05" in policy.cognitive_version
    assert (
        policy.inclusion_probability(analyzer_decision="false", judge_decision="false")
        == 0.05
    )
    with pytest.raises(ValueError):
        policy.inclusion_probability(analyzer_decision="alert", judge_decision="false")


def test_cognitive_exact_census_and_review_is_not_insufficient():
    estimate = estimate_cognitive_quality(
        [
            cell("alert", "review", 2, (1, 0, 1, 0)),
            cell("no_alert", "no_alert", 3, (0, 2, 0, 1)),
        ]
    )
    assert estimate["analyzer"]["accuracy"]["value"] == 0.75
    assert estimate["judge"]["accuracy"]["value"] == 0.75
    assert estimate["analyzer"]["classes"]["alert"]["precision"]["value"] == 0.5
    assert estimate["judge"]["classes"]["review"]["recall"]["value"] == 1
    assert estimate["insufficient_information"]["value"] == 0.2
    assert estimate["analyzer"]["accuracy"]["ci_low"] == 0.75
    assert estimate["analyzer"]["accuracy"]["ci_high"] == 0.75


def test_cognitive_stratified_not_raw_sample_accuracy():
    estimate = estimate_cognitive_quality(
        [
            cell("alert", "alert", 10, (5, 5, 0, 0)),
            cell("no_alert", "no_alert", 100, (0, 5, 0, 0)),
        ]
    )
    accuracy = estimate["analyzer"]["accuracy"]
    assert accuracy["value"] == pytest.approx(105 / 110)
    assert accuracy["ci_low"] < accuracy["value"] < accuracy["ci_high"]
    assert estimate["analyzer"]["confusion_matrix"]["alert"]["no_alert"]["value"] == 5


def test_cognitive_missing_cell_never_fabricates_metrics():
    estimate = estimate_cognitive_quality(
        [
            cell("alert", "alert", 1, (1, 0, 0, 0)),
            cell("no_alert", "no_alert", 100, (0, 0, 0, 0)),
        ]
    )
    assert estimate["empty_cells"] == ["no_alert/no_alert"]
    assert estimate["analyzer"]["accuracy"]["value"] is None
    assert estimate_cognitive_quality([])["analyzer"]["accuracy"]["value"] is None


def test_cognitive_blind_snapshot_only_source_messages_and_focus():
    payload = json.dumps(
        {
            "conversation": {
                "context": {"chat_type": "private"},
                "previous_messages": [
                    {
                        "id": "M1",
                        "text": "hello",
                        "sender": "P1",
                        "date": "2026-12-28",
                        "time": "10:00",
                        "model_reason": "secret",
                    },
                ],
                "latest_messages": [
                    {"id": "M2", "sender": "Child (monitored child)", "text": "hi"}
                ],
            },
            "situation": {"description": "secret"},
            "mapped_latest_ids": ["M2"],
            "decision": "alert",
        }
    )
    blind = json.loads(_blind_cognitive_input(payload))
    assert blind["target_message_ids"] == ["M2"]
    assert [m["id"] for m in blind["messages"]] == ["M1", "M2"]
    assert blind["messages"][0]["date"] == "2026-12-28"
    assert "secret" not in json.dumps(blind)
    assert "decision" not in blind


@pytest.mark.parametrize("label", COGNITIVE_DECISIONS)
def test_cognitive_gold_keeps_three_way_label(label):
    resolved = resolve_representative_ground_truth("cognitive", label, None)
    assert not isinstance(resolved, InvestigationRejection)
    assert resolved.decision is None
    assert resolved.situation_decision == label


def test_insufficient_never_gold():
    assert isinstance(
        resolve_representative_ground_truth(
            "cognitive", "insufficient_information", None
        ),
        InvestigationRejection,
    )
    assert isinstance(
        resolve_representative_ground_truth("cognitive", "true", None),
        InvestigationRejection,
    )
