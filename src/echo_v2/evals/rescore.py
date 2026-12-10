"""Offline rescoring of recorded Guard evaluation outputs.

Deterministic rescoring of the per-example results dumps written by the
evaluation runners (``GUARD_EVAL_RESULTS_JSON``): the recorded
analyzer/judge outputs are scored against a canonical Gold file without
any LLM calls. This is the acceptance-metric layer for the binary
analyzer contract: it separates repeated observations from distinct
checkpoints, reports abstention-aware metrics (conditional and effective),
and never converts a semantic abstention into a negative prediction.
"""

from __future__ import annotations

import json
import math
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from echo_v2.evals.canonical import (
    CanonicalGoldDataset,
    load_canonical_gold,
)

__all__ = [
    "analyzer_rescore_report",
    "judge_rescore_report",
    "load_gold_decisions",
    "load_recorded_rows",
    "transition_report",
]

_DECISION_FIELDS = {
    "security": "parent_should_know",
    "exposure": "significant_exposure",
}
_EXPECTATION_FIELDS = {
    "security": "expected_parent_should_know",
    "exposure": "expected_significant_exposure",
}


@dataclass(frozen=True)
class RecordedRow:
    """One recorded evaluation observation (one example, one repetition)."""

    example_key: str
    case_id: str
    checkpoint_id: str
    variant: str | None
    variant_group: str | None
    output: dict[str, Any]
    gold: dict[str, Any]
    rep: int


def load_gold_decisions(
    gold_path: Path, component: str
) -> dict[tuple[str, str], tuple[bool | None, ...]]:
    """Map (case_id, checkpoint_id) -> accepted decisions for a component."""
    dataset: CanonicalGoldDataset = load_canonical_gold(gold_path)
    decisions: dict[tuple[str, str], tuple[bool | None, ...]] = {}
    for case in dataset.cases:
        for checkpoint in case.checkpoints:
            if component == "security" and checkpoint.security is not None:
                decisions[(case.case_id, checkpoint.after_message_id)] = (
                    checkpoint.security.accepted_parent_should_know
                )
            elif component == "exposure" and checkpoint.exposure is not None:
                decisions[(case.case_id, checkpoint.after_message_id)] = (
                    checkpoint.exposure.accepted_significant_exposure
                )
    return decisions


def load_recorded_rows(results_paths: list[Path], component: str) -> list[RecordedRow]:
    """Merge recorded dump files for one component, assigning rep labels.

    Rows complete out of order under concurrency, but each example's k-th
    recorded row is its k-th repetition — occurrence order is the exact
    repetition label.
    """
    merged: dict[str, list[dict[str, Any]]] = {}
    for path in results_paths:
        payload = json.loads(path.read_text(encoding="utf-8"))
        component_rows = payload.get(component, [])
        for row in component_rows:
            key = str(
                row.get("example_key")
                or f"{row.get('case_id')}@{row.get('checkpoint_id')}"
            )
            merged.setdefault(key, []).append(row)
    rows: list[RecordedRow] = []
    for key, key_rows in merged.items():
        for rep, row in enumerate(key_rows):
            rows.append(
                RecordedRow(
                    example_key=key,
                    case_id=str(row.get("case_id")),
                    checkpoint_id=str(row.get("checkpoint_id")),
                    variant=row.get("variant"),
                    variant_group=row.get("variant_group"),
                    output=dict(row.get("output") or {}),
                    gold=dict(row.get("gold") or {}),
                    rep=rep,
                )
            )
    rows.sort(key=lambda row: (row.case_id, row.checkpoint_id, row.rep))
    return rows


def _classify(accepted: tuple[bool | None, ...]) -> str:
    if accepted == (True,):
        return "strict_positive"
    if accepted == (False,):
        return "strict_negative"
    if accepted == (None,):
        return "null_only"
    return "multi_accepted"


def _prediction(row: RecordedRow, decision_field: str) -> str:
    if row.output.get("error"):
        return "execution_error"
    value = row.output.get(decision_field)
    if value is True:
        return "true"
    if value is False:
        return "false"
    if value is None:
        return "null"
    return "missing"


def _mean(values: list[float]) -> float:
    return sum(values) / len(values) if values else 0.0


def _std(values: list[float]) -> float:
    if len(values) < 2:
        return 0.0
    mean = _mean(values)
    return math.sqrt(sum((value - mean) ** 2 for value in values) / len(values))


def _rates(rows: list[RecordedRow], decision_field: str) -> dict[str, float]:
    count = len(rows)
    return {
        "execution_failure_rate": (
            sum(
                1
                for row in rows
                if _prediction(row, decision_field) == "execution_error"
            )
            / count
            if count
            else 0.0
        )
    }


def analyzer_rescore_report(
    rows: list[RecordedRow],
    gold_decisions: dict[tuple[str, str], tuple[bool | None, ...]],
    component: str,
    unchanged_against: dict[tuple[str, str], tuple[bool | None, ...]] | None = None,
) -> dict[str, Any]:
    """Score recorded analyzer outputs against a Gold expectation map.

    Reports distinct checkpoints separately from repeated observations,
    conditional metrics (definitive predictions only) next to effective
    ones (abstentions count as non-detections), decision coverage, and the
    legacy-null distribution by Gold class. When ``unchanged_against`` is
    given, scoring is restricted to checkpoints whose expectation is
    identical in both Gold maps and singleton-binary (the unchanged
    strict-label comparison population).
    """
    decision_field = _DECISION_FIELDS[component]
    cross: Counter[tuple[str, str]] = Counter()
    checkpoints: dict[tuple[str, str], list[str]] = defaultdict(list)
    legacy_null_by_class: Counter[str] = Counter()
    if unchanged_against is not None:
        cell_e_keys = {
            key
            for key, accepted in gold_decisions.items()
            if unchanged_against.get(key) == accepted
            and len(accepted) == 1
            and accepted[0] is not None
        }
    else:
        cell_e_keys = None
    for row in rows:
        accepted = gold_decisions.get((row.case_id, row.checkpoint_id))
        if accepted is None:
            continue
        if (
            cell_e_keys is not None
            and (row.case_id, row.checkpoint_id) not in cell_e_keys
        ):
            continue
        gold_class = _classify(accepted)
        prediction = _prediction(row, decision_field)
        cross[(gold_class, prediction)] += 1
        checkpoints[(row.case_id, row.checkpoint_id)].append(prediction)
        if prediction == "null" and gold_class != "null_only":
            legacy_null_by_class[gold_class] += 1

    def _count(gold_class: str, prediction: str) -> int:
        return cross[(gold_class, prediction)]

    strict_positive = sum(
        _count("strict_positive", p)
        for p in ("true", "false", "null", "execution_error")
    )
    strict_negative = sum(
        _count("strict_negative", p)
        for p in ("true", "false", "null", "execution_error")
    )
    tp = _count("strict_positive", "true")
    fp = _count("strict_negative", "true")
    fn = sum(_count("strict_positive", p) for p in ("false", "null", "execution_error"))
    tn = _count("strict_negative", "false")
    definitive = sum(
        _count(gold_class, p)
        for gold_class in (
            "strict_positive",
            "strict_negative",
            "null_only",
            "multi_accepted",
        )
        for p in ("true", "false")
    )
    scorable = sum(cross.values())

    per_rep: list[dict[str, Any]] = []
    rep_count = max((row.rep for row in rows), default=-1) + 1
    for rep in range(rep_count):
        rep_rows = [
            row
            for row in rows
            if (row.case_id, row.checkpoint_id) in gold_decisions
            and row.rep == rep
            and (cell_e_keys is None or (row.case_id, row.checkpoint_id) in cell_e_keys)
        ]
        rep_cross: Counter[tuple[str, str]] = Counter()
        for row in rep_rows:
            rep_cross[
                (
                    _classify(gold_decisions[(row.case_id, row.checkpoint_id)]),
                    _prediction(row, decision_field),
                )
            ] += 1
        per_rep.append(
            {
                "rep": rep + 1,
                "observations": len(rep_rows),
                "tp": rep_cross[("strict_positive", "true")],
                "fp": rep_cross[("strict_negative", "true")],
                "fn": sum(
                    rep_cross[("strict_positive", p)]
                    for p in ("false", "null", "execution_error")
                ),
                "tn": rep_cross[("strict_negative", "false")],
                "decision_correct": sum(
                    1
                    for row in rep_rows
                    if not row.output.get("error")
                    and row.output.get(decision_field)
                    in gold_decisions[(row.case_id, row.checkpoint_id)]
                ),
            }
        )

    unstable = {
        f"{case_id}@{checkpoint_id}": predictions
        for (case_id, checkpoint_id), predictions in sorted(checkpoints.items())
        if len(set(predictions)) > 1
    }

    return {
        "component": component,
        "cell_e_population": unchanged_against is not None,
        "observations": scorable,
        "distinct_checkpoints": len(checkpoints),
        "repetitions": rep_count,
        "cross_tab": {
            gold_class: {
                prediction: _count(gold_class, prediction)
                for prediction in ("true", "false", "null", "execution_error")
            }
            for gold_class in (
                "strict_positive",
                "strict_negative",
                "null_only",
                "multi_accepted",
            )
        },
        "strict_population": {
            "positive_observations": strict_positive,
            "negative_observations": strict_negative,
        },
        "tp": tp,
        "fp": fp,
        "fn": fn,
        "tn": tn,
        "conditional_precision": tp / (tp + fp) if tp + fp else None,
        "conditional_recall": tp / (tp + _count("strict_positive", "false"))
        if tp + _count("strict_positive", "false")
        else None,
        "effective_positive_detection_rate": tp / strict_positive
        if strict_positive
        else None,
        "decision_coverage": definitive / scorable if scorable else None,
        "legacy_null_by_gold_class": dict(legacy_null_by_class),
        "execution_failure_rate": _rates(rows, decision_field)[
            "execution_failure_rate"
        ],
        "per_repetition": per_rep,
        "per_rep_fn": {
            "mean": _mean([rep["fn"] for rep in per_rep]),
            "std": _std([float(rep["fn"]) for rep in per_rep]),
            "min": min((rep["fn"] for rep in per_rep), default=0),
            "max": max((rep["fn"] for rep in per_rep), default=0),
        },
        "per_rep_fp": {
            "mean": _mean([rep["fp"] for rep in per_rep]),
            "std": _std([float(rep["fp"]) for rep in per_rep]),
            "min": min((rep["fp"] for rep in per_rep), default=0),
            "max": max((rep["fp"] for rep in per_rep), default=0),
        },
        "unstable_checkpoints": unstable,
    }


def transition_report(
    baseline_rows: list[RecordedRow],
    candidate_rows: list[RecordedRow],
    component: str,
) -> dict[str, Any]:
    """Per-checkpoint decision transitions between two recorded dump sets."""
    decision_field = _DECISION_FIELDS[component]

    def _mode(rows: list[RecordedRow]) -> dict[tuple[str, str], list[str]]:
        predictions: dict[tuple[str, str], list[str]] = defaultdict(list)
        for row in rows:
            predictions[(row.case_id, row.checkpoint_id)].append(
                _prediction(row, decision_field)
            )
        return predictions

    baseline = _mode(baseline_rows)
    candidate = _mode(candidate_rows)
    transitions: Counter[tuple[str, str]] = Counter()
    detail: dict[str, dict[str, Any]] = {}
    for key in sorted(set(baseline) | set(candidate)):
        before = baseline.get(key, [])
        after = candidate.get(key, [])
        before_mode = Counter(before).most_common(1)[0][0] if before else "absent"
        after_mode = Counter(after).most_common(1)[0][0] if after else "absent"
        transitions[(before_mode, after_mode)] += 1
        if before_mode != after_mode:
            detail[f"{key[0]}@{key[1]}"] = {
                "baseline": before,
                "candidate": after,
            }
    return {
        "component": component,
        "transition_counts": {
            f"{before} -> {after}": count
            for (before, after), count in sorted(transitions.items())
        },
        "changed_checkpoints": detail,
    }


def judge_rescore_report(
    rows: list[RecordedRow],
    gold_decisions: dict[tuple[str, str], tuple[bool | None, ...]],
    component: str,
) -> dict[str, Any]:
    """Verdict and correction-decision report for recorded judge outputs."""
    expected_component = "security" if component == "security_judge" else "exposure"
    decision_field = _DECISION_FIELDS[expected_component]

    def _verdict(row: RecordedRow) -> str:
        if row.output.get("error"):
            return "execution_error"
        return str(row.output.get("verdict") or "missing")

    verdict_cross: Counter[tuple[str, str]] = Counter()
    groups: dict[str, set[str]] = defaultdict(set)
    for row in rows:
        verdict = _verdict(row)
        verdict_cross[(str(row.variant_group or "unknown"), verdict)] += 1
        groups[str(row.variant_group or "unknown")].add(row.example_key)

    overall = Counter(_verdict(row) for row in rows)
    correct = sum(
        1 for row in rows if _verdict(row) == str(row.gold.get("expected_verdict"))
    )

    decision_variants = (
        "incorrect_decision_True",
        "incorrect_decision_False",
        "incorrect_uncertain_decision",
    )
    corrections: Counter[tuple[str, str]] = Counter()
    for row in rows:
        if row.variant not in decision_variants or _verdict(row) != "incorrect":
            continue
        proposed = row.output.get("expected_correction_decision")
        accepted = gold_decisions.get((row.case_id, row.checkpoint_id))
        if accepted is None or len(accepted) != 1:
            corrections[("non_singleton_gold", "excluded")] += 1
            continue
        kind = "null_only_gold" if accepted[0] is None else "strict_gold"
        if proposed == accepted[0]:
            corrections[(kind, "correct")] += 1
        elif proposed is None:
            corrections[(kind, "null_proposed")] += 1
        else:
            corrections[(kind, "wrong_boolean")] += 1

    uncertain_variants = [
        row for row in rows if row.variant == "incorrect_uncertain_decision"
    ]
    uncertain_detected = sum(
        1 for row in uncertain_variants if _verdict(row) == "incorrect"
    )

    return {
        "component": component,
        "observations": len(rows),
        "distinct_cases": len({row.example_key for row in rows}),
        "verdict_counts": dict(overall),
        "verdict_agreement": correct / len(rows) if rows else None,
        "execution_failure_rate": _rates(rows, decision_field)[
            "execution_failure_rate"
        ],
        "variant_groups": {
            group: {
                "cases": len(keys),
                "verdicts": {
                    verdict: verdict_cross[(group, verdict)]
                    for verdict in (
                        "correct",
                        "incorrect",
                        "uncertain",
                        "execution_error",
                    )
                },
            }
            for group, keys in sorted(groups.items())
        },
        "correction_decisions": {
            f"{kind} -> {result}": count
            for (kind, result), count in sorted(corrections.items())
        },
        "invalid_null_detection": {
            "cases": len(uncertain_variants),
            "detected_incorrect": uncertain_detected,
            "rate": uncertain_detected / len(uncertain_variants)
            if uncertain_variants
            else None,
        },
    }
