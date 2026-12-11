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

``--representative`` switches the source to the stratified representative
review samples collected in Ops Center: PostgreSQL is the single source
of truth for labels and corrections (``guard_review_samples`` joined to
``guard_judge_evaluations`` for the byte-exact conversation snapshot,
read from ``DATABASE_URL``), so label corrections are picked up
automatically on re-export — no LangSmith intermediary. Candidates
require the conversation, so samples whose evaluation has aged out of
``GUARD_JUDGE_RETENTION_DAYS`` are reported as unexportable (retention
is never extended).

Usage:
    .venv/bin/python scripts/export_guard_feedback_candidates.py [--output PATH]
    .venv/bin/python scripts/export_guard_feedback_candidates.py --representative [--output PATH]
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
    RepresentativeReview,
    build_export_report,
    build_representative_export_report,
    dump_proposal,
    fetch_completed_annotations,
    validate_candidates_against_gold,
)

GOLD_PATH = ROOT / "tests/evaluation/guard/gold/canonical_v1.json"

_REVIEW_QUERY = (
    "SELECT s.id::text AS sample_id, s.guard_type, s.human_label, "
    "j.serialized_input "
    "FROM guard_review_samples s "
    "LEFT JOIN guard_judge_evaluations j ON j.id = s.evaluation_id "
    "WHERE s.status = 'reviewed' AND s.human_label IS NOT NULL"
)


def _load_representative_reviews() -> tuple[list[RepresentativeReview], list[str]]:
    """Read labeled samples + conversations from PostgreSQL (source of truth).

    Returns the exportable reviews and the ids of reviewed samples whose
    evaluation has expired under the retention window (unexportable —
    reported, never fabricated or replaced).
    """
    import json as _json

    import psycopg

    from echo_v2.services.guard_parent_feedback_review_payload import (
        sanitize_conversation_snapshot,
    )

    url = os.environ.get("DATABASE_URL", "")
    if not url:
        print(
            "ERROR: DATABASE_URL is not set — the representative export "
            "reads labels and conversations from PostgreSQL.",
            file=sys.stderr,
        )
        sys.exit(1)
    url = url.replace("postgresql+psycopg://", "postgresql://")
    reviews: list[RepresentativeReview] = []
    expired: list[str] = []
    with psycopg.connect(url) as conn, conn.cursor() as cur:
        cur.execute(_REVIEW_QUERY)
        for sample_id, guard_type, label, serialized_input in cur.fetchall():
            if not serialized_input:
                expired.append(str(sample_id))
                continue
            try:
                snapshot = _json.loads(serialized_input)
            except (TypeError, ValueError):
                expired.append(str(sample_id))
                continue
            reviews.append(
                RepresentativeReview(
                    sample_id=str(sample_id),
                    guard_type=str(guard_type),
                    label=str(label),
                    conversation_snapshot=sanitize_conversation_snapshot(snapshot),
                )
            )
    return reviews, expired


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--queue-id",
        default=os.environ.get("GUARD_PARENT_FEEDBACK_ANNOTATION_QUEUE_ID", ""),
        help="Annotation queue ID (default: GUARD_PARENT_FEEDBACK_ANNOTATION_QUEUE_ID)",
    )
    parser.add_argument(
        "--representative",
        action="store_true",
        help="Export stratified representative review samples directly from "
        "PostgreSQL (DATABASE_URL) instead of parent-feedback reviews; "
        "labels and corrections come from guard_review_samples, so "
        "corrections are included on re-export.",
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
    if not args.representative and not args.queue_id:
        print(
            "ERROR: queue id missing — set "
            "GUARD_PARENT_FEEDBACK_ANNOTATION_QUEUE_ID or pass --queue-id",
            file=sys.stderr,
        )
        sys.exit(1)

    gold = load_canonical_gold(GOLD_PATH)
    if args.representative:
        reviews, expired = _load_representative_reviews()
        report = build_representative_export_report(reviews, gold=gold)
        print("Representative review Gold candidate export")
        print(f"labeled PostgreSQL samples reviewed: {len(reviews)}")
        # Retention boundary: reviewed samples whose conversation is gone
        # keep their statistical label but cannot become candidates.
        print(
            f"reviewed samples no longer exportable (conversation expired "
            f"under retention): {len(expired)}"
        )
        for sample_id in expired:
            print(f"  unexportable {sample_id}")
    else:
        client = Client(api_key=os.environ.get("LANGSMITH_API_KEY", ""))
        annotations = asyncio.run(
            fetch_completed_annotations(
                client, queue_id=args.queue_id, limit=args.limit
            )
        )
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
    print(f"Proposal written: {args.output}")
    print(
        f"Review the proposal, merge approved cases into "
        f"{GOLD_PATH.relative_to(ROOT)}, then run "
        "scripts/sync_guard_datasets.py."
    )


if __name__ == "__main__":
    main()
