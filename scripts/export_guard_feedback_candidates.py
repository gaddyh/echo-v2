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

``--investigation`` switches the source to APPROVED investigation
regression candidates (human validations from the judge-evaluation
investigation panels). Approval binds to the effective labeling version,
so the export strictly re-verifies each approval against the latest
review event while the evaluation lives — superseded or conflicting
approvals are excluded and reported, never silently exported. Approved
candidates whose evaluation has aged out export from the case snapshot
stored at approval time (explicitly reported). Same-fingerprint
approvals for different guard types merge into one canonical
multi-expectation case. Investigation feedback is selection-biased; these
candidates never enter representative sampling or PPI.

Usage:
    .venv/bin/python scripts/export_guard_feedback_candidates.py [--output PATH]
    .venv/bin/python scripts/export_guard_feedback_candidates.py --representative [--output PATH]
    .venv/bin/python scripts/export_guard_feedback_candidates.py --investigation [--output PATH]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from langsmith import Client

from echo_v2.evals.canonical import load_canonical_gold
from echo_v2.evals.feedback_candidates import (
    ExportReport,
    InvestigationRejection,
    InvestigationReview,
    RepresentativeReview,
    assemble_investigation_fragments,
    build_export_report,
    build_representative_export_report,
    dump_proposal,
    fetch_completed_annotations,
    investigation_expectation,
    resolve_investigation_ground_truth,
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

_APPROVED_QUERY = (
    "SELECT d.fingerprint, d.guard_type, d.labeling_version, d.candidate_case "
    "FROM guard_regression_candidate_decisions d "
    "WHERE d.decision = 'approved' AND d.candidate_case IS NOT NULL "
    "ORDER BY d.fingerprint, d.guard_type"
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


def _load_investigation_fragments() -> tuple[
    list[dict[str, Any]], list[str], list[str]
]:
    """Read approved investigation candidates from PostgreSQL (source of truth).

    Fails closed on unresolved conflicts using the SAME shared identity and
    conflict semantics as the listing and approval paths
    (``investigation_identity_conflicts``): an approval whose candidate
    identity carries conflicting human ground truths — from any evaluation —
    is excluded and reported, never silently exported. Durable supersession
    markers (written synchronously when a later review changes an approved
    labeling version) are honored, so a superseded approval can never become
    exportable again through later evaluation/event expiry. Live
    evaluations are strictly re-verified against the latest review event;
    approved candidates whose evaluation has aged out export from the
    stored approval-time case snapshot (reported, not silent).
    """
    import json as _json

    import psycopg

    from echo_v2.evals.feedback_candidates import investigation_identity_conflicts
    from echo_v2.services.guard_parent_feedback_review_payload import (
        sanitize_conversation_snapshot,
    )

    url = os.environ.get("DATABASE_URL", "")
    if not url:
        print(
            "ERROR: DATABASE_URL is not set — the investigation export reads "
            "approved candidates from PostgreSQL.",
            file=sys.stderr,
        )
        sys.exit(1)
    url = url.replace("postgresql+psycopg://", "postgresql://")
    fragments: list[dict[str, Any]] = []
    excluded: list[str] = []
    expired_verified: list[str] = []
    with psycopg.connect(url) as conn, conn.cursor() as cur:
        # Every latest human review event joined with its evaluation — the
        # full derivation input, so identity conflicts cannot be bypassed
        # by approving (or exporting) through a single evaluation.
        cur.execute(
            """
            WITH latest AS (
                SELECT DISTINCT ON (evaluation_id)
                    evaluation_id, human_verdict, ground_truth,
                    reviewer_user_id, created_at
                FROM guard_judge_review_events
                WHERE event_type = 'human_review'
                ORDER BY evaluation_id, created_at DESC
            )
            SELECT l.evaluation_id::text, l.human_verdict, l.ground_truth,
                   l.reviewer_user_id::text, l.created_at,
                   j.guard_type, j.analyzer_output, j.judge_result,
                   j.serialized_input
            FROM latest l
            JOIN guard_judge_evaluations j ON j.id = l.evaluation_id
            """
        )
        all_reviews: list[InvestigationReview] = []
        for (
            evaluation_id,
            human_verdict,
            ground_truth,
            reviewer_user_id,
            reviewed_at,
            guard_type,
            analyzer_output,
            judge_result,
            serialized_input,
        ) in cur.fetchall():
            try:
                snapshot = sanitize_conversation_snapshot(_json.loads(serialized_input))
            except (TypeError, ValueError):
                continue
            all_reviews.append(
                InvestigationReview(
                    evaluation_id=str(evaluation_id),
                    guard_type=str(guard_type),
                    verdict=str(human_verdict),
                    reviewer_user_id=str(reviewer_user_id),
                    reviewed_at=reviewed_at.isoformat(),
                    explicit_ground_truth=(
                        dict(ground_truth) if ground_truth else None
                    ),
                    analyzer_output=dict(analyzer_output or {}),
                    judge_result=dict(judge_result or {}),
                    conversation_snapshot=snapshot,
                )
            )
        conflicts = investigation_identity_conflicts(all_reviews)

        cur.execute(_APPROVED_QUERY)
        for fingerprint, guard_type, labeling, candidate_case in cur.fetchall():
            fragment = candidate_case
            if not isinstance(fragment, dict):
                excluded.append("approved disposition without a case snapshot")
                continue
            case_id = str(fragment.get("case_id"))
            if (labeling or {}).get("superseded"):
                excluded.append(
                    f"{case_id}: approval superseded by a later review "
                    "(marked at submission time) — re-approval required"
                )
                continue
            if (fingerprint, guard_type) in conflicts:
                excluded.append(
                    f"{case_id}: candidate identity has conflicting human "
                    "ground truths across evaluations — resolve manually"
                )
                continue
            evaluation_id = (fragment.get("review") or {}).get("evaluation_id")
            if not evaluation_id:
                excluded.append(f"{case_id}: fragment has no evaluation reference")
                continue
            cur.execute(
                "SELECT guard_type, analyzer_output, judge_result, serialized_input "
                "FROM guard_judge_evaluations WHERE id = %s",
                (evaluation_id,),
            )
            evaluation = cur.fetchone()
            if evaluation is None:
                # The evaluation aged out of retention; events cascade with
                # it. Supersession was durably marked at submission time, so
                # an unmarked approval exports its stored snapshot.
                expired_verified.append(case_id)
                fragments.append(fragment)
                continue
            cur.execute(
                "SELECT human_verdict, ground_truth, reviewer_user_id::text, "
                "created_at FROM guard_judge_review_events "
                "WHERE event_type = 'human_review' AND evaluation_id = %s "
                "ORDER BY created_at DESC LIMIT 1",
                (evaluation_id,),
            )
            event = cur.fetchone()
            if event is None:
                excluded.append(
                    f"{case_id}: evaluation exists but its review events are "
                    "gone — resolve manually"
                )
                continue
            human_verdict, ground_truth, reviewer_user_id, reviewed_at = event
            try:
                snapshot = sanitize_conversation_snapshot(_json.loads(evaluation[3]))
            except (TypeError, ValueError):
                excluded.append(
                    f"{case_id}: evaluation snapshot unparseable — resolve manually"
                )
                continue
            review = InvestigationReview(
                evaluation_id=str(evaluation_id),
                guard_type=str(guard_type),
                verdict=str(human_verdict),
                reviewer_user_id=str(reviewer_user_id),
                reviewed_at=reviewed_at.isoformat(),
                explicit_ground_truth=dict(ground_truth) if ground_truth else None,
                analyzer_output=dict(evaluation[1] or {}),
                judge_result=dict(evaluation[2] or {}),
                conversation_snapshot=snapshot,
            )
            resolved = resolve_investigation_ground_truth(review)
            if isinstance(resolved, InvestigationRejection):
                excluded.append(
                    f"{case_id}: approval superseded — the latest review no "
                    f"longer yields a candidate ({resolved.reason})"
                )
                continue
            if investigation_expectation(str(guard_type), resolved) != fragment.get(
                "expectation"
            ):
                excluded.append(
                    f"{case_id}: approval superseded — the latest review changed "
                    "the ground truth; re-approval required"
                )
                continue
            fragments.append(fragment)
    return fragments, excluded, expired_verified


def _investigation_report(
    fragments: list[dict[str, Any]],
    excluded: list[str],
    *,
    gold: Any,
) -> ExportReport:
    """Assemble approved fragments and apply the canonical Gold dedup.

    Reuses the canonical fingerprint deduplication and merge-proposal
    logic: conversations already present in canonical Gold become merge
    proposals (never duplicate cases), exactly like the other export
    sources. Structural dataset validation alone is applied afterwards by
    the caller via ``validate_candidates_against_gold``.
    """
    from echo_v2.evals.feedback_candidates import _gold_fingerprint_map

    cases, conflicts = assemble_investigation_fragments(fragments)
    gold_fingerprints = _gold_fingerprint_map(gold)
    report = ExportReport()
    report.rejections = [("excluded-approval", reason) for reason in excluded]
    report.rejections.extend(conflicts)
    for candidate in cases:
        if candidate.fingerprint in gold_fingerprints:
            guard_types = [
                key
                for key in ("security", "exposure", "newsletter")
                if key in candidate.case["checkpoints"][0]
            ]
            for guard_type in guard_types:
                report.merge_proposals.append(
                    {
                        "existing_case_id": gold_fingerprints[candidate.fingerprint],
                        "run_id": candidate.case_id,
                        "proposal": (
                            f"add {guard_type} expectation "
                            + json.dumps(
                                candidate.case["checkpoints"][0][guard_type],
                                ensure_ascii=False,
                            )
                        ),
                    }
                )
            continue
        report.candidates.append(candidate)
    return report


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
        "--investigation",
        action="store_true",
        help="Export APPROVED investigation regression candidates (human "
        "validations from judge-evaluation investigation panels) directly "
        "from PostgreSQL (DATABASE_URL). Superseded approvals are excluded "
        "and reported; approved-then-expired candidates export from the "
        "stored approval-time snapshot.",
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
    if not args.representative and not args.investigation and not args.queue_id:
        print(
            "ERROR: queue id missing — set "
            "GUARD_PARENT_FEEDBACK_ANNOTATION_QUEUE_ID or pass --queue-id",
            file=sys.stderr,
        )
        sys.exit(1)

    gold = load_canonical_gold(GOLD_PATH)
    if args.investigation:
        fragments, excluded, expired_verified = _load_investigation_fragments()
        report = _investigation_report(fragments, excluded, gold=gold)
        print("Investigation regression-candidate Gold export")
        print(
            "approved candidates verified live: "
            f"{max(len(fragments) - len(expired_verified), 0)}"
        )
        print(
            "approved candidates exported from stored snapshots (evaluation "
            "expired — verified against the approval-time labeling version "
            f"only): {len(expired_verified)}"
        )
        for case_id in expired_verified:
            print(f"  expired-verified {case_id}")
    elif args.representative:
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
