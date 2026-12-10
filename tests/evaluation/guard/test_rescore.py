"""Tests for the offline rescoring of recorded Guard evaluation outputs."""

from __future__ import annotations

import json
from pathlib import Path

from echo_v2.evals.rescore import (
    analyzer_rescore_report,
    judge_rescore_report,
    load_gold_decisions,
    load_recorded_rows,
    transition_report,
)

GOLD_PATH = Path(__file__).resolve().parent / "gold" / "canonical_v1.json"


def _write_results(path: Path, component: str, rows: list[dict]) -> Path:
    payload: dict[str, list[dict]] = {}
    if path.exists():
        payload = json.loads(path.read_text(encoding="utf-8"))
    payload[component] = rows
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def _analyzer_row(
    *,
    case_id: str,
    checkpoint_id: str,
    decision: object,
    rep_gold: list | None = None,
    error: str | None = None,
) -> dict:
    return {
        "example_key": f"security:{case_id}:{checkpoint_id}",
        "case_id": case_id,
        "checkpoint_id": checkpoint_id,
        "origin": "synthetic",
        "gold": {"expected_parent_should_know": rep_gold or [True]},
        "output": {
            "parent_should_know": decision,
            "evidence_message_ids": [],
            "error": error,
        },
        "scores": {},
    }


def _gold_map(tmp_path: Path) -> Path:
    """A minimal canonical Gold with one case covering the four classes."""
    gold = {
        "schema_version": "guard-canonical-v1",
        "cases": [
            {
                "case_id": "rescore_case",
                "title": "rescore",
                "family": "f",
                "chat_type": "group",
                "split": "dev",
                "origin": "synthetic",
                "source": "test",
                "child_name": "Shay",
                "annotations": {},
                "messages": [
                    {"id": "m1", "sender": "other", "text": "a"},
                    {"id": "m2", "sender": "other", "text": "b"},
                ],
                "checkpoints": [
                    {
                        "after_message_id": "m1",
                        "security": {
                            "accepted_parent_should_know": [True],
                        },
                        "exposure": {
                            "accepted_significant_exposure": [False],
                        },
                    },
                    {
                        "after_message_id": "m2",
                        "security": {
                            "accepted_parent_should_know": [False],
                        },
                    },
                ],
            }
        ],
    }
    path = tmp_path / "gold.json"
    path.write_text(json.dumps(gold), encoding="utf-8")
    return path


def test_analyzer_rescore_reports_conditional_and_effective_metrics(
    tmp_path: Path,
) -> None:
    gold_path = _gold_map(tmp_path)
    results = _write_results(
        tmp_path / "results.json",
        "security",
        [
            _analyzer_row(
                case_id="rescore_case",
                checkpoint_id="m1",
                decision=True,
                rep_gold=[True],
            ),
            _analyzer_row(
                case_id="rescore_case",
                checkpoint_id="m1",
                decision=None,
                rep_gold=[True],
            ),
            _analyzer_row(
                case_id="rescore_case",
                checkpoint_id="m2",
                decision=False,
                rep_gold=[False],
            ),
        ],
    )

    rows = load_recorded_rows([results], "security")
    gold = load_gold_decisions(gold_path, "security")
    report = analyzer_rescore_report(rows, gold, "security")

    assert report["observations"] == 3
    assert report["distinct_checkpoints"] == 2
    assert report["repetitions"] == 2
    assert report["tp"] == 1
    assert report["tn"] == 1
    assert report["fp"] == 0
    # One abstention on a strict positive: effective FN, excluded from
    # the conditional denominator, visible in coverage and the
    # legacy-null distribution — never converted to a negative.
    assert report["fn"] == 1
    assert report["conditional_precision"] == 1.0
    assert report["conditional_recall"] == 1.0
    assert report["effective_positive_detection_rate"] == 0.5
    assert report["decision_coverage"] == 2 / 3
    assert report["legacy_null_by_gold_class"] == {"strict_positive": 1}
    assert report["cross_tab"]["strict_positive"]["null"] == 1
    assert report["per_repetition"][0]["tp"] == 1
    assert report["per_repetition"][1]["fn"] == 1
    assert report["unstable_checkpoints"] == {"rescore_case@m1": ["true", "null"]}


def test_analyzer_rescore_excludes_unlabeled_checkpoints(tmp_path: Path) -> None:
    gold_path = _gold_map(tmp_path)
    results = _write_results(
        tmp_path / "results.json",
        "security",
        [
            _analyzer_row(
                case_id="unknown_case",
                checkpoint_id="m1",
                decision=True,
                rep_gold=[True],
            )
        ],
    )

    rows = load_recorded_rows([results], "security")
    gold = load_gold_decisions(gold_path, "security")
    report = analyzer_rescore_report(rows, gold, "security")

    assert report["observations"] == 0
    assert report["distinct_checkpoints"] == 0


def test_transition_report_modes_and_changes(tmp_path: Path) -> None:
    baseline = _write_results(
        tmp_path / "baseline.json",
        "security",
        [
            _analyzer_row(
                case_id="rescore_case",
                checkpoint_id="m1",
                decision=None,
                rep_gold=[True],
            ),
            _analyzer_row(
                case_id="rescore_case",
                checkpoint_id="m2",
                decision=False,
                rep_gold=[False],
            ),
        ],
    )
    candidate = _write_results(
        tmp_path / "candidate.json",
        "security",
        [
            _analyzer_row(
                case_id="rescore_case",
                checkpoint_id="m1",
                decision=True,
                rep_gold=[True],
            ),
            _analyzer_row(
                case_id="rescore_case",
                checkpoint_id="m2",
                decision=False,
                rep_gold=[False],
            ),
        ],
    )

    baseline_rows = load_recorded_rows([baseline], "security")
    candidate_rows = load_recorded_rows([candidate], "security")
    report = transition_report(baseline_rows, candidate_rows, "security")

    assert report["transition_counts"] == {"null -> true": 1, "false -> false": 1}
    assert report["changed_checkpoints"] == {
        "rescore_case@m1": {
            "baseline": ["null"],
            "candidate": ["true"],
        }
    }


def test_analyzer_rescore_restricts_to_cell_e_population(tmp_path: Path) -> None:
    gold_path = _gold_map(tmp_path)
    results = _write_results(
        tmp_path / "results.json",
        "security",
        [
            _analyzer_row(
                case_id="rescore_case",
                checkpoint_id="m1",
                decision=True,
                rep_gold=[True],
            ),
            _analyzer_row(
                case_id="rescore_case",
                checkpoint_id="m2",
                decision=None,
                rep_gold=[False],
            ),
        ],
    )
    # A second gold where m2's expectation changed ([False] -> [None, False]):
    # cell E excludes m2, so its abstention must not enter the metrics.
    changed = json.loads(gold_path.read_text(encoding="utf-8"))
    changed["cases"][0]["checkpoints"][1]["security"]["accepted_parent_should_know"] = [
        None,
        False,
    ]
    changed_path = tmp_path / "gold_changed.json"
    changed_path.write_text(json.dumps(changed), encoding="utf-8")

    rows = load_recorded_rows([results], "security")
    gold = load_gold_decisions(gold_path, "security")
    other = load_gold_decisions(changed_path, "security")
    report = analyzer_rescore_report(rows, gold, "security", unchanged_against=other)

    assert report["cell_e_population"] is True
    assert report["distinct_checkpoints"] == 1
    assert report["observations"] == 1
    assert report["tp"] == 1
    assert report["fn"] == 0
    assert report["legacy_null_by_gold_class"] == {}


def test_judge_rescore_reports_correction_accuracy(tmp_path: Path) -> None:
    gold_path = _gold_map(tmp_path)
    rows_payload = [
        {
            "example_key": "judge:rescore_case:m1:incorrect_decision_False",
            "case_id": "rescore_case",
            "checkpoint_id": "m1",
            "variant": "incorrect_decision_False",
            "variant_group": "decision_error",
            "origin": "synthetic",
            "gold": {"expected_verdict": "incorrect"},
            "output": {
                "verdict": "incorrect",
                "failure_categories": ["potential_false_negative"],
                "expected_correction_decision": True,
                "error": None,
            },
            "scores": {},
        },
        {
            "example_key": "judge:rescore_case:m1:incorrect_decision_True",
            "case_id": "rescore_case",
            "checkpoint_id": "m1",
            "variant": "incorrect_decision_True",
            "variant_group": "decision_error",
            "origin": "synthetic",
            "gold": {"expected_verdict": "incorrect"},
            "output": {
                "verdict": "incorrect",
                "failure_categories": ["potential_false_positive"],
                "expected_correction_decision": None,
                "error": None,
            },
            "scores": {},
        },
        {
            "example_key": "judge:rescore_case:m1:incorrect_uncertain_decision",
            "case_id": "rescore_case",
            "checkpoint_id": "m1",
            "variant": "incorrect_uncertain_decision",
            "variant_group": "uncertain_decision_error",
            "origin": "synthetic",
            "gold": {"expected_verdict": "incorrect"},
            "output": {
                "verdict": "incorrect",
                "failure_categories": ["potential_excessive_caution"],
                "expected_correction_decision": True,
                "error": None,
            },
            "scores": {},
        },
    ]
    results = _write_results(tmp_path / "results.json", "security_judge", rows_payload)

    rows = load_recorded_rows([results], "security_judge")
    gold = load_gold_decisions(gold_path, "security")
    report = judge_rescore_report(rows, gold, "security_judge")

    assert report["observations"] == 3
    assert report["distinct_cases"] == 3
    assert report["verdict_agreement"] == 1.0
    assert report["correction_decisions"] == {
        "strict_gold -> correct": 2,
        "strict_gold -> null_proposed": 1,
    }
    assert report["invalid_null_detection"] == {
        "cases": 1,
        "detected_incorrect": 1,
        "rate": 1.0,
    }
    assert report["variant_groups"]["decision_error"]["cases"] == 2
