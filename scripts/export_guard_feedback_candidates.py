"""Export approved parent-feedback annotations as canonical Gold candidates.

Retrieves completed annotations from the dedicated LangSmith annotation
queue (``echo-guard-parent-feedback-negative``), validates them (labels,
rationale, evidence references, snapshot completeness, privacy
eligibility), and produces a canonical-schema-compatible candidate file
— a proposed diff for human review and merge into
``tests/evaluation/guard/gold/canonical_v1.json``.

Dry-run by default: prints the report and writes nothing. ``--output``
writes the proposal file (canonical JSON, ``split=candidate``,
``origin=real_pseudonymized`` — subject to the existing upload-restriction
gates). Never mutates canonical Gold, never syncs to LangSmith — after a
human merges approved candidates, use ``scripts/sync_guard_datasets.py``.

Usage:
    .venv/bin/python scripts/export_guard_feedback_candidates.py [--output PATH]
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from langsmith import Client

from echo_v2.evals.canonical import load_canonical_gold
from echo_v2.evals.feedback_candidates import (
    build_export_report,
    dump_proposal,
    fetch_completed_annotations,
    validate_candidates_against_gold,
)

GOLD_PATH = ROOT / "tests/evaluation/guard/gold/canonical_v1.json"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--queue-id",
        default=os.environ.get("GUARD_PARENT_FEEDBACK_ANNOTATION_QUEUE_ID", ""),
        help="Annotation queue ID (default: GUARD_PARENT_FEEDBACK_ANNOTATION_QUEUE_ID)",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Write the canonical-schema candidate proposal to this path "
        "(dry-run by default — nothing is written without this flag)",
    )
    parser.add_argument("--limit", type=int, default=None)
    args = parser.parse_args()

    load_dotenv(ROOT / ".env")
    if not args.queue_id:
        print(
            "ERROR: queue id missing — set GUARD_PARENT_FEEDBACK_ANNOTATION_QUEUE_ID "
            "or pass --queue-id",
            file=sys.stderr,
        )
        sys.exit(1)

    client = Client(api_key=os.environ.get("LANGSMITH_API_KEY", ""))
    annotations = asyncio.run(
        fetch_completed_annotations(
            client, queue_id=args.queue_id, limit=args.limit
        )
    )
    gold = load_canonical_gold(GOLD_PATH)
    report = build_export_report(annotations, gold=gold)

    print("Parent-feedback Gold candidate export")
    print(f"completed annotations reviewed: {len(annotations)}")
    print(report.render())

    if not report.candidates:
        print("\nNo candidates — nothing to write.")
        return

    validate_candidates_against_gold(report, gold=gold)
    print("\nCombined dataset validation (gold + candidates): OK")

    if args.output is None:
        print(
            "\nDry run — no files written. Re-run with --output PATH to write "
            "the proposal; merge approved candidates into canonical Gold "
            "manually, then run scripts/sync_guard_datasets.py."
        )
        return
    dump_proposal(report, args.output)
    print(f"\nProposal written: {args.output}")
    print(
        "Review the proposal, merge approved cases into "
        f"{GOLD_PATH.relative_to(ROOT)}, then run "
        "scripts/sync_guard_datasets.py."
    )


if __name__ == "__main__":
    main()
