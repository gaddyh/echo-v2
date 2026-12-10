"""Offline deterministic rescoring of recorded Guard evaluation runs.

Loads the per-example results dumps written by the evaluation runners
(``GUARD_EVAL_RESULTS_JSON``) and scores the recorded outputs against a
canonical Gold file — zero LLM calls, zero network access. Used by the
binary-contract evaluation to score recorded runs against alternative Gold
versions (labeling-contract cells) and to produce the abstention-aware
metric suite (conditional and effective metrics, decision coverage,
legacy-null distribution) with per-repetition variance.

Usage:
    .venv/bin/python scripts/rescore_guard_recorded_runs.py \\
        --component security --gold tests/evaluation/guard/gold/canonical_v1.json \\
        --results tests/evaluation/results/pr1_baseline_public.json \\
        --results tests/evaluation/results/pr1_baseline_restricted.json

    # Per-checkpoint transitions vs a candidate dump set:
    ... --compare-results tests/evaluation/results/pr1_candidate_public.json

Judge components (security_judge / exposure_judge) report verdict
agreement by variant group and correction-decision accuracy. The tool
never modifies Gold, dumps, or remote datasets.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from echo_v2.evals.rescore import (
    analyzer_rescore_report,
    judge_rescore_report,
    load_gold_decisions,
    load_recorded_rows,
    transition_report,
)

ANALYZER_COMPONENTS = ("security", "exposure")
JUDGE_COMPONENTS = ("security_judge", "exposure_judge")


def _parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--component",
        required=True,
        choices=(*ANALYZER_COMPONENTS, *JUDGE_COMPONENTS),
    )
    parser.add_argument(
        "--gold",
        required=True,
        type=Path,
        help="canonical Gold JSON to score against",
    )
    parser.add_argument(
        "--results",
        required=True,
        action="append",
        type=Path,
        help="recorded results dump (repeatable; merged)",
    )
    parser.add_argument(
        "--compare-results",
        action="append",
        type=Path,
        default=[],
        help="second dump set for per-checkpoint transitions (repeatable)",
    )
    parser.add_argument(
        "--cell-e-gold",
        type=Path,
        default=None,
        help=(
            "restrict analyzer scoring to checkpoints whose expectation is "
            "identical in --gold and this Gold file and singleton-binary "
            "(the unchanged strict-label comparison population)"
        ),
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=None,
        help="write the JSON report to this path instead of stdout",
    )
    return parser.parse_args(argv)


def main(argv: list[str]) -> int:
    args = _parse_args(argv)
    for path in [*args.results, *args.compare_results]:
        if not path.exists():
            print(f"error: results file not found: {path}", file=sys.stderr)
            return 2
    if not args.gold.exists():
        print(f"error: gold file not found: {args.gold}", file=sys.stderr)
        return 2

    rows = load_recorded_rows(args.results, args.component)
    if not rows:
        print(f"error: no rows for component {args.component!r}", file=sys.stderr)
        return 2

    if args.component in ANALYZER_COMPONENTS:
        gold = load_gold_decisions(args.gold, args.component)
        unchanged = (
            load_gold_decisions(args.cell_e_gold, args.component)
            if args.cell_e_gold
            else None
        )
        if unchanged is not None:
            for path in [args.cell_e_gold]:
                if not path.exists():
                    print(f"error: gold file not found: {path}", file=sys.stderr)
                    return 2
        report = analyzer_rescore_report(
            rows, gold, args.component, unchanged_against=unchanged
        )
        if args.compare_results:
            compare_rows = load_recorded_rows(args.compare_results, args.component)
            report["transitions"] = transition_report(
                rows, compare_rows, args.component
            )
    else:
        expected = "security" if args.component == "security_judge" else "exposure"
        gold = load_gold_decisions(args.gold, expected)
        report = judge_rescore_report(rows, gold, args.component)

    payload = json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(payload + "\n", encoding="utf-8")
        print(f"report written: {args.out}")
    else:
        print(payload)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
