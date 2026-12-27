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

``--candidates`` switches the source to APPROVED regression candidates
from PostgreSQL (``DATABASE_URL``) — ONE lifecycle for both feedback
sources: investigation human validations and representative review
labels. Only candidates approved in the Guard Overview "Feedback &
Regression Candidates" section are exportable; there is no export path
that bypasses the approval mechanism. Approval binds to the effective
labeling version, so the export strictly re-verifies each approval while
its label source lives (the latest ``human_review`` event for
investigation candidates, the current ``guard_review_samples`` label for
representative candidates — representative labels survive evaluation
retention, so post-expiry corrections still supersede) — superseded or
conflicting approvals are excluded and reported, never silently
exported. Approved candidates whose conversation evidence has aged out
export from the case snapshot stored at approval time (explicitly
reported). Same-fingerprint approvals for different guard types merge
into one canonical multi-expectation case. Representative labels
establish binary ground truth only; investigation feedback is
selection-biased. Neither ever enters PPI — approving or rejecting a
regression candidate has no effect on quality estimation.

Usage:
    .venv/bin/python scripts/export_guard_feedback_candidates.py [--output PATH]
    .venv/bin/python scripts/export_guard_feedback_candidates.py --candidates [--output PATH]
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

from dataclasses import replace

from langsmith import Client

from echo_v2.evals.canonical import load_canonical_gold
from echo_v2.evals.feedback_candidates import (
    ExportReport,
    InvestigationRejection,
    InvestigationReview,
    ResolvedGroundTruth,
    assemble_investigation_fragments,
    build_export_report,
    cognitive_situation_snapshot,
    dump_proposal,
    fetch_completed_annotations,
    investigation_expectation,
    merge_ground_truths,
    remap_stage_evidence,
    resolve_cognitive_ground_truth,
    resolve_cognitive_incident_ground_truth,
    resolve_investigation_ground_truth,
    resolve_representative_ground_truth,
    validate_candidates_against_gold,
)
from echo_v2.services.guard_parent_feedback_review_payload import (
    snapshot_content_fingerprint,
)

GOLD_PATH = ROOT / "tests/evaluation/guard/gold/canonical_v1.json"

_APPROVED_QUERY = (
    "SELECT d.fingerprint, d.guard_type, d.labeling_version, d.candidate_case "
    "FROM guard_regression_candidate_decisions d "
    "WHERE d.decision = 'approved' AND d.candidate_case IS NOT NULL "
    "ORDER BY d.fingerprint, d.guard_type"
)


def _load_candidate_fragments() -> tuple[list[dict[str, Any]], list[str], list[str]]:
    """Read approved regression candidates from PostgreSQL (source of truth).

    One export path for BOTH feedback sources (investigation validations
    and representative labels) — there is no unapproved export. Fails
    closed on unresolved conflicts using the shared identity semantics
    across BOTH sources: an approval whose candidate identity carries
    conflicting human ground truths — from any evaluation or sample — is
    excluded and reported, never silently exported. Durable supersession
    markers (written synchronously when a later label changes an approved
    labeling version) are honored, so a superseded approval can never
    become exportable again through later evaluation/event expiry. Live
    label sources are strictly re-verified: investigation approvals
    against the latest ``human_review`` event while the evaluation lives,
    representative approvals against the current
    ``guard_review_samples`` label (which survives evaluation retention,
    so post-expiry corrections still supersede). Approved candidates
    whose evidence has aged out export from the stored approval-time
    case snapshot (reported, not silent).
    """
    import json as _json

    import psycopg

    from echo_v2.services.guard_parent_feedback_review_payload import (
        sanitize_conversation_snapshot,
    )

    url = os.environ.get("DATABASE_URL", "")
    if not url:
        print(
            "ERROR: DATABASE_URL is not set — the candidates export reads "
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
                   j.serialized_input, a.chat_id
            FROM latest l
            JOIN guard_judge_evaluations j ON j.id = l.evaluation_id
            LEFT JOIN guard_simple_assessments a ON a.id = j.assessment_id
            """
        )
        all_reviews: list[InvestigationReview] = []
        labels: dict[tuple[str, str], list[ResolvedGroundTruth]] = {}
        # Situation-level cognitive ground truths (the Cognitive Judge
        # panel reviews): the situation's staged input is normalized to
        # the shared snapshot shape BEFORE fingerprinting, exactly like
        # the derivation — never mixed into the binary investigation
        # population.
        cognitive_labels: dict[tuple[str, str], ResolvedGroundTruth] = {}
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
            chat_id,
        ) in cur.fetchall():
            if str(guard_type) == "cognitive":
                resolved = resolve_cognitive_ground_truth(
                    verdict=str(human_verdict),
                    ground_truth=dict(ground_truth) if ground_truth else None,
                    analyzer_output=dict(analyzer_output or {}),
                    judge_result=dict(judge_result or {}),
                )
                if isinstance(resolved, InvestigationRejection):
                    continue
                chat_type = (
                    "group" if str(chat_id or "").endswith("@g.us") else "private"
                )
                try:
                    snapshot = cognitive_situation_snapshot(
                        _json.loads(serialized_input), chat_type
                    )
                    fingerprint = snapshot_content_fingerprint(snapshot)
                except (TypeError, ValueError):
                    continue
                cognitive_labels[(fingerprint, "cognitive")] = resolved
                labels.setdefault((fingerprint, "cognitive"), []).append(resolved)
                continue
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
        # Cross-source identity reconciliation: representative binary
        # labels (with their optional auxiliary payloads) are ground
        # truths for their (fingerprint, guard type) identity, MERGED
        # with the investigation ground truths — a missing auxiliary
        # label is never a contradiction; only merge failures (different
        # decisions, or two different explicitly-assigned auxiliary
        # values) fail the identity closed (never silently exported).
        for review in all_reviews:
            resolved = resolve_investigation_ground_truth(review)
            if isinstance(resolved, InvestigationRejection):
                continue
            fingerprint = snapshot_content_fingerprint(review.conversation_snapshot)
            labels.setdefault((fingerprint, review.guard_type), []).append(resolved)
        representative_labels: dict[str, ResolvedGroundTruth] = {}
        cur.execute(
            """
            SELECT s.id::text, s.guard_type, s.human_label, j.serialized_input,
                   aux.ground_truth, ca.chat_type, ca.diagnostics->>'identity_mode'
            FROM guard_review_samples s
            LEFT JOIN guard_judge_evaluations j ON j.id = s.evaluation_id
            LEFT JOIN guard_simple_assessments ca ON s.guard_type = 'cognitive' AND ca.id = s.assessment_id
            LEFT JOIN LATERAL (
                SELECT e.ground_truth
                FROM guard_judge_review_events e
                WHERE e.sample_id = s.id
                  AND e.event_type = 'representative_review'
                ORDER BY e.created_at DESC
                LIMIT 1
            ) aux ON TRUE
            WHERE s.status = 'reviewed' AND s.human_label IS NOT NULL
            """
        )
        for (
            sample_id,
            guard_type,
            human_label,
            serialized_input,
            auxiliary,
            cognitive_chat_type,
            identity_mode,
        ) in cur.fetchall():
            resolved = resolve_representative_ground_truth(
                str(guard_type),
                str(human_label),
                dict(auxiliary) if auxiliary else None,
            )
            if isinstance(resolved, InvestigationRejection):
                continue
            # The label survives evaluation retention (the sample row and
            # its events persist); identity grouping additionally needs a
            # loadable conversation snapshot for the fingerprint.
            if not serialized_input:
                representative_labels[str(sample_id)] = resolved
                continue
            try:
                if str(guard_type) == "cognitive":
                    if cognitive_chat_type not in ("private", "group", "channel"):
                        raise ValueError("missing cognitive assessment context")
                    snapshot = cognitive_situation_snapshot(
                        _json.loads(serialized_input),
                        cognitive_chat_type,
                        identity_mode=identity_mode or "legacy",
                    )
                else:
                    snapshot = sanitize_conversation_snapshot(
                        _json.loads(serialized_input)
                    )
            except (TypeError, ValueError):
                representative_labels[str(sample_id)] = resolved
                continue
            fingerprint = snapshot_content_fingerprint(snapshot)
            labels.setdefault((fingerprint, str(guard_type)), []).append(resolved)
            representative_labels[str(sample_id)] = resolved
        # Operator incident reviews: latest per (incident, assessment) —
        # the same cross-source identity reconciliation (the sanitized
        # snapshot travels with the review, so no evaluation join).
        cur.execute(
            """
            WITH latest AS (
                SELECT r.*,
                       ROW_NUMBER() OVER (
                           PARTITION BY r.incident_id, r.assessment_id
                           ORDER BY r.created_at DESC
                       ) AS rn
                  FROM guard_incident_reviews r
            )
            SELECT l.guard_type, l.ground_truth, l.corrections,
                   l.conversation_snapshot,
                   (a.diagnostics->>'cognitive_status') IS NOT NULL
                       AS assessment_cognitive
              FROM latest l
              LEFT JOIN guard_simple_assessments a
                ON l.guard_type = 'security' AND a.id::text = l.assessment_id
             WHERE l.rn = 1
            """
        )
        incident_review_labels: dict[tuple[str, str], ResolvedGroundTruth] = {}
        for (
            guard_type,
            ground_truth,
            corrections,
            conversation_snapshot,
            assessment_cognitive,
        ) in cur.fetchall():
            try:
                snapshot = _json.loads(
                    conversation_snapshot
                    if isinstance(conversation_snapshot, str)
                    else _json.dumps(conversation_snapshot or {})
                )
                fingerprint = snapshot_content_fingerprint(snapshot)
            except (TypeError, ValueError):
                continue
            if assessment_cognitive:
                # A review of a COGNITIVE assessment resolves through
                # the shared cognitive incident resolver — batch-level
                # verdicts never invent situation truth — and is keyed
                # as a 'cognitive' identity, never a binary security one.
                resolved = resolve_cognitive_incident_ground_truth(
                    dict(corrections) if corrections else None
                )
                if isinstance(resolved, InvestigationRejection):
                    continue
                labels.setdefault((fingerprint, "cognitive"), []).append(resolved)
                incident_review_labels[("cognitive", fingerprint)] = resolved
                continue
            payload = dict(ground_truth or {})
            if "decision" not in payload:
                continue
            resolved = ResolvedGroundTruth(
                decision=bool(payload["decision"]),
                category=payload.get("category"),
                child_role=payload.get("child_role"),
                source="incident_review",
            )
            labels.setdefault((fingerprint, str(guard_type)), []).append(resolved)
            incident_review_labels[(str(guard_type), fingerprint)] = resolved
        conflicts: set[tuple[str, str]] = set()
        for key, items in labels.items():
            merged, _provenance = merge_ground_truths(items)
            if isinstance(merged, InvestigationRejection):
                conflicts.add(key)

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
                    "ground truths across feedback sources — resolve manually"
                )
                continue
            review_meta = fragment.get("review") or {}
            evaluation_id = review_meta.get("evaluation_id")
            if not evaluation_id:
                excluded.append(f"{case_id}: fragment has no evaluation reference")
                continue
            # The approval binds to the identity's EFFECTIVE (merged) labels:
            # both feedback sources, reconciled with the shared merge
            # semantics (missing auxiliary labels are not contradictions).
            identity_items = labels.get((str(fingerprint), str(guard_type)), [])
            effective, _provenance = (
                merge_ground_truths(identity_items) if identity_items else (None, None)
            )
            if isinstance(effective, InvestigationRejection):
                # Defensive: conflicted identities were excluded above.
                continue
            if review_meta.get("source") == "representative":
                # Representative approvals re-verify against the identity's
                # effective labels — the sample's own label (which survives
                # evaluation retention) anchors verification when no
                # loadable identity labels remain.
                sample_id = review_meta.get("sample_id")
                if not sample_id:
                    excluded.append(
                        f"{case_id}: representative fragment has no sample reference"
                    )
                    continue
                if effective is None:
                    cur.execute(
                        """
                        SELECT s.human_label, s.guard_type, aux.ground_truth
                        FROM guard_review_samples s
                        LEFT JOIN LATERAL (
                            SELECT e.ground_truth
                            FROM guard_judge_review_events e
                            WHERE e.sample_id = s.id
                              AND e.event_type = 'representative_review'
                            ORDER BY e.created_at DESC
                            LIMIT 1
                        ) aux ON TRUE
                        WHERE s.id = %s
                        """,
                        (sample_id,),
                    )
                    row = cur.fetchone()
                    if row is None:
                        expired_verified.append(case_id)
                        fragments.append(fragment)
                        continue
                    current = resolve_representative_ground_truth(
                        str(row[1]), str(row[0]), dict(row[2]) if row[2] else None
                    )
                    if isinstance(current, InvestigationRejection):
                        excluded.append(
                            f"{case_id}: approval superseded — the current "
                            "representative label no longer yields a candidate"
                        )
                        continue
                    effective = current
                if str(guard_type) == "cognitive":
                    effective = replace(
                        effective,
                        stage_expectations=remap_stage_evidence(
                            effective.stage_expectations,
                            dict(fragment.get("evidence_id_map") or {}),
                        ),
                    )
                if investigation_expectation(str(guard_type), effective) != (
                    fragment.get("expectation")
                ):
                    excluded.append(
                        f"{case_id}: approval superseded — the effective "
                        "labels changed; re-approval required"
                    )
                    continue
                fragments.append(fragment)
                continue
            if review_meta.get("source") == "incident_review":
                # Incident approvals re-verify against the identity's
                # effective labels; the review's own latest ground truth
                # (which survives evaluation retention — the snapshot and
                # labels live on the review row) anchors verification when
                # no loadable identity labels remain.
                incident_id = review_meta.get("incident_id")
                review_assessment_id = review_meta.get("assessment_id")
                if not incident_id or not review_assessment_id:
                    excluded.append(
                        f"{case_id}: incident fragment has no incident reference"
                    )
                    continue
                if effective is None:
                    row = incident_review_labels.get(
                        (str(guard_type), str(fingerprint))
                    )
                    if row is None:
                        cur.execute(
                            """
                            SELECT r.ground_truth, r.corrections,
                                   (a.diagnostics->>'cognitive_status')
                                       IS NOT NULL AS assessment_cognitive
                              FROM guard_incident_reviews r
                              LEFT JOIN guard_simple_assessments a
                                ON r.guard_type = 'security'
                               AND a.id::text = r.assessment_id
                             WHERE r.incident_id = %s AND r.assessment_id = %s
                             ORDER BY r.created_at DESC
                             LIMIT 1
                            """,
                            (incident_id, review_assessment_id),
                        )
                        current = cur.fetchone()
                        if current is None:
                            expired_verified.append(case_id)
                            fragments.append(fragment)
                            continue
                        if current[2]:
                            # A cognitive incident review re-verifies
                            # through the cognitive resolver — batch-level
                            # verdicts never invent situation truth.
                            row = resolve_cognitive_incident_ground_truth(
                                dict(current[1]) if current[1] else None
                            )
                            if isinstance(row, InvestigationRejection):
                                excluded.append(
                                    f"{case_id}: approval superseded — the "
                                    "current incident review carries no "
                                    "situation-level ground truth "
                                    "(batch-level feedback without an "
                                    "explicit expected policy decision)"
                                )
                                continue
                        else:
                            payload = dict(current[0] or {})
                            if "decision" not in payload:
                                excluded.append(
                                    f"{case_id}: approval superseded — the "
                                    "current incident review carries no decision"
                                )
                                continue
                            row = ResolvedGroundTruth(
                                decision=bool(payload["decision"]),
                                category=payload.get("category"),
                                child_role=payload.get("child_role"),
                                source="incident_review",
                            )
                    effective = row
                if str(guard_type) == "cognitive":
                    # Cognitive incident approvals re-verify with the
                    # SAME evidence-id remapping as judge-review
                    # approvals: the fragment's evidence ids are the
                    # case's opaque message ids, so the live stage
                    # expectations are remapped through the stored
                    # approval-time id map first (same ids, same labels).
                    effective = replace(
                        effective,
                        stage_expectations=remap_stage_evidence(
                            effective.stage_expectations,
                            dict(fragment.get("evidence_id_map") or {}),
                        ),
                    )
                if investigation_expectation(str(guard_type), effective) != (
                    fragment.get("expectation")
                ):
                    excluded.append(
                        f"{case_id}: approval superseded — the effective "
                        "labels changed; re-approval required"
                    )
                    continue
                fragments.append(fragment)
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
            if effective is None:
                excluded.append(
                    f"{case_id}: approval superseded — the latest review no "
                    "longer yields a candidate"
                )
                continue
            if str(guard_type) == "cognitive":
                # Cognitive re-verification compares the LIVE stage
                # expectations against the approval-time fragment — the
                # fragment's evidence ids are the case's opaque ids, so
                # the live ones are remapped through the stored
                # approval-time id map first (same ids, same labels).
                effective = replace(
                    effective,
                    stage_expectations=remap_stage_evidence(
                        effective.stage_expectations,
                        dict(fragment.get("evidence_id_map") or {}),
                    ),
                )
            if investigation_expectation(str(guard_type), effective) != fragment.get(
                "expectation"
            ):
                excluded.append(
                    f"{case_id}: approval superseded — the effective labels "
                    "changed; re-approval required"
                )
                continue
            fragments.append(fragment)
    return fragments, excluded, expired_verified


def _candidate_report(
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
                for key in ("security", "exposure", "newsletter", "cognitive")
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
        "--candidates",
        action="store_true",
        help="Export APPROVED regression candidates (BOTH feedback sources: "
        "investigation validations and representative review labels) directly "
        "from PostgreSQL (DATABASE_URL). Superseded or conflicting approvals "
        "are excluded and reported; approved-then-expired candidates export "
        "from the stored approval-time snapshot. There is no unapproved "
        "export path.",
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
    if not args.candidates and not args.queue_id:
        print(
            "ERROR: queue id missing — set "
            "GUARD_PARENT_FEEDBACK_ANNOTATION_QUEUE_ID or pass --queue-id "
            "(or use --candidates for approved regression candidates)",
            file=sys.stderr,
        )
        sys.exit(1)

    gold = load_canonical_gold(GOLD_PATH)
    if args.candidates:
        fragments, excluded, expired_verified = _load_candidate_fragments()
        report = _candidate_report(fragments, excluded, gold=gold)
        print("Approved regression-candidate Gold export (both feedback sources)")
        print(
            "approved candidates verified live: "
            f"{max(len(fragments) - len(expired_verified), 0)}"
        )
        print(
            "approved candidates exported from stored snapshots (evidence "
            "expired — verified against the approval-time labeling version "
            f"only): {len(expired_verified)}"
        )
        for case_id in expired_verified:
            print(f"  expired-verified {case_id}")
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
