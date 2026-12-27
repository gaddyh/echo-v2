"""Feedback-derived canonical Gold regression candidates.

Completes the feedback loops: every human validation submitted from the
shared investigation panel (``guard_judge_review_events`` rows with
``event_type='human_review'``) AND every valid representative review label
(``guard_review_samples`` rows recorded blind in the stratified sample) is
turned — synchronously and deterministically, with no LLM calls — into an
actionable regression candidate for canonical Gold, manageable from the
Guard Overview page.

Architecture (derive + decisions table):

* Candidates are **derived on read** from the review events, the
  representative labels, the exact persisted evaluation snapshots
  (byte-exact ``serialized_input``, sanitized) and the canonical Gold
  file. Nothing derivable is persisted.
* Only genuinely non-derivable human decisions are persisted:
  ``guard_regression_candidate_decisions`` approve/reject dispositions keyed
  by conversation fingerprint AND guard type (labels for different guard
  types never overwrite each other and are never contradictions). One
  candidate lifecycle and one approval mechanism serve BOTH feedback
  sources — source is attribution, never a separate path.
* Representative annotations establish binary ground truth only — no
  category, child role or evidence correctness is inferred from them,
  and representative labels are never modified by approval, rejection or
  label enrichment.
* Approval binds to the effective labeling version — a later correction
  (from either source) surfaces as ``conflict`` and requires re-approval
  before the candidate can be exported. Approval snapshots the sanitized
  canonical case fragment so the export works after the evaluation
  snapshot expires (the disposition row is child-account-cascaded;
  pseudonymized, never anonymous — see the retention matrix in
  ``docs/privacy-launch-readiness.md``).
* Gold-membership statuses read the deployed ``canonical_v1.json``
  read-only (content-hash labeled, cached) and are indicative only; the
  export script remains the authoritative gate. A missing/unreadable file
  degrades Gold-dependent checks to "unknown" — never fabricated.
* Selection-biased feedback (investigations open specific evaluations) and
  representative labels share the candidate lifecycle, but only
  representative labels enter quality estimation — investigation
  feedback never becomes a representative observation
  (``guard_review_samples`` / PPI stay untouched — the DB CHECK on
  ``guard_judge_review_events`` already enforces the separation), and
  regression approval or rejection never affects the estimator.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import UUID

from sqlalchemy import null as sa_null
from sqlalchemy import text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from echo_v2.evals.canonical import (
    CanonicalGoldDataset,
    _parse_case,
    _validate_case,
    load_canonical_gold,
)
from echo_v2.evals.feedback_candidates import (
    InvestigationRejection,
    InvestigationReview,
    ResolvedGroundTruth,
    assemble_investigation_fragments,
    cognitive_situation_snapshot,
    investigation_expectation,
    merge_ground_truths,
    remap_stage_evidence,
    resolve_cognitive_ground_truth,
    resolve_cognitive_incident_ground_truth,
    resolve_investigation_ground_truth,
    resolve_representative_ground_truth,
)
from echo_v2.persistence.orm import GuardRegressionCandidateDecisionRow
from echo_v2.services.guard_conversation import (
    GUARD_IDENTITY_MODES,
    IDENTITY_MODE_LEGACY,
)
from echo_v2.services.guard_parent_feedback_review_payload import (
    sanitize_conversation_snapshot,
    snapshot_chat_type,
    snapshot_content_fingerprint,
)

__all__ = ["GuardRegressionCandidatesService"]

_logger = logging.getLogger("echo_v2.services.guard_regression_candidates")

# The participant-identity mode of the reviewed assessment, read from
# the assessment table matching the evaluation's guard type (recorded
# in diagnostics at analysis time; NULL for historical rows = legacy).
_ASSESSMENT_IDENTITY_MODE_JOIN = """
LEFT JOIN LATERAL (
    SELECT s.diagnostics->>'identity_mode' AS identity_mode
      FROM guard_simple_assessments s
     WHERE j.guard_type IN ('security', 'cognitive') AND s.id = j.assessment_id
    UNION ALL
    SELECT e.diagnostics->>'identity_mode'
      FROM guard_exposure_assessments e
     WHERE j.guard_type = 'exposure' AND e.id = j.assessment_id
    UNION ALL
    SELECT n.diagnostics->>'identity_mode'
      FROM guard_newsletter_assessments n
     WHERE j.guard_type = 'newsletter' AND n.id = j.assessment_id
) ident ON TRUE
"""


def _row_identity_mode(row: Any) -> str:
    """The assessment's recorded identity mode; legacy for historical rows."""
    mode = str(row.get("identity_mode") or "").strip()
    return mode if mode in GUARD_IDENTITY_MODES else IDENTITY_MODE_LEGACY


_STATUSES = (
    "awaiting_approval",
    "approved",
    "conflict",
    "in_gold",
    "rejected",
    "no_candidate",
    "unavailable",
)
_GUARD_TYPES = ("security", "exposure", "newsletter", "cognitive")
# Analyzer populations for the candidate listing: ``current`` covers the
# analyzers that still run (the Cognitive Analyzer and the Newsletter
# analyzer — the learning section's scope), ``legacy`` the historical
# binary Security/Exposure populations. Newsletter spans both eras (it
# runs in every mode), so its candidates count as current.
_POPULATIONS: dict[str, tuple[str, ...]] = {
    "current": ("cognitive", "newsletter"),
    "legacy": ("security", "exposure"),
}
_DEFAULT_GOLD_PATH = (
    Path(__file__).resolve().parents[3]
    / "tests"
    / "evaluation"
    / "guard"
    / "gold"
    / "canonical_v1.json"
)


@dataclass(frozen=True)
class _Derived:
    """One derived candidate (or non-candidate outcome) per evaluation.

    ``source`` records the feedback surface that produced the label:
    ``investigation`` (a ``human_review`` event from the shared
    investigation panel), ``representative`` (a blind label from the
    stratified representative sample), ``incident_review`` (an operator
    incident review) or ``cognitive_judge`` (a situation-level human
    review from the Cognitive Judge investigation panel — a cognitive
    candidate preserving the three-valued decision and stage
    expectations, never a binary reduction). ``review_event_id`` is the
    id of the labeling reference — the review event for investigation
    items, the sample row for representative items (``sample_id``).
    """

    evaluation_id: str
    assessment_id: str
    child_user_id: str
    guard_type: str
    fingerprint: str
    chat_type: str | None
    verdict: str
    reviewer_user_id: str
    reviewed_at: datetime
    review_event_id: str
    ground_truth: ResolvedGroundTruth | None
    reason: str | None
    analyzer_decision: bool | None
    judge_decision: bool | None
    failure_categories: list[str]
    snapshot: dict[str, Any]
    source: str = "investigation"
    sample_id: str | None = None
    # Incident-review source only: the reviewed incident (the review event
    # is the evaluation identity; the incident re-verifies the approval).
    incident_id: str | None = None
    # Per-field provenance of the identity-merged auxiliary labels
    # ({"category": "investigation", ...}) — which feedback source
    # contributed each explicitly assigned label.
    label_provenance: dict[str, str] | None = None
    # Cognitive situation candidates: the reviewed situation key, the
    # three-valued analyzer decision and the judge's independent final
    # judgment (never a binary reduction).
    situation_key: str | None = None
    analyzer_situation_decision: str | None = None
    judge_situation_decision: str | None = None


@dataclass(frozen=True)
class _Disposition:
    """The persisted approve/reject decision for one candidate identity."""

    fingerprint: str
    guard_type: str
    decision: str
    labeling_version: dict[str, Any]
    decided_by: str
    decided_at: datetime
    note: str | None


class GuardRegressionCandidatesService:
    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        gold_path: str | None = None,
        decisions_enabled: bool = True,
    ) -> None:
        self._session_factory = session_factory
        configured = gold_path or os.environ.get("GUARD_CANONICAL_GOLD_PATH", "")
        self._gold_path = Path(configured) if configured else _DEFAULT_GOLD_PATH
        self._gold_cache: tuple[str, CanonicalGoldDataset | None] | None = None
        # Privacy gate: approving a candidate persists the sanitized case
        # snapshot beyond evaluation retention — disabled until the
        # retention-matrix extension is explicitly approved (see
        # docs/privacy-launch-readiness.md; derivation stays available).
        self.decisions_enabled = decisions_enabled

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    async def outcome_for_evaluation(self, evaluation_id: str) -> dict[str, Any] | None:
        """The current candidate outcome for one evaluation (post-submit).

        Identity-aware: conflicts with another evaluation of the same
        (fingerprint, guard type) surface as ``conflict`` here, not only in
        the listing.
        """
        derived = await self._derive()
        target = self._find(derived, evaluation_id)
        if target is None:
            return None
        gold, _gold_source = self._load_gold()
        dispositions = await self._dispositions()
        conflicts = self._identity_conflicts(derived)
        return self._candidate_view(
            target, dispositions, gold, identity_conflicts=conflicts
        )

    async def process_submission(
        self, evaluation_id: str, *, session: AsyncSession | None = None
    ) -> dict[str, Any] | None:
        """Synchronous post-submission processing: outcome + reconciliation.

        Derives the identity state after a new review event and durably
        invalidates any approval whose bound labeling version the new event
        superseded (``labeling_version.superseded``). This closes the
        expiry hole: a superseded approval can never become exportable
        again merely because its source evaluation or review events later
        expired — the invalidation is persisted while the supersession is
        observable.

        Pass ``session`` to run inside a caller-owned transaction (no
        commit here) so the label and this invalidation commit atomically
        — a crash between them can never leave a superseded approval
        un-marked. The invalidating UPDATE is guarded by the labeling
        version it read (optimistic concurrency): a concurrently
        re-approved disposition is never clobbered by a stale
        supersession marker.
        """
        derived = await self._derive(session=session)
        target = self._find(derived, evaluation_id)
        if target is None:
            return None
        if target.fingerprint:
            dispositions = await self._dispositions(session=session)
            disposition = dispositions.get((target.fingerprint, target.guard_type))
            if (
                disposition is not None
                and disposition.decision == "approved"
                and (
                    target.ground_truth is None
                    or not self._labels_match(disposition, target.ground_truth)
                )
            ):
                labeling_version = {
                    **disposition.labeling_version,
                    "superseded": True,
                    "superseded_by_event": target.review_event_id,
                }

                async def _invalidate(active: AsyncSession) -> None:
                    await active.execute(
                        text(
                            "UPDATE guard_regression_candidate_decisions "
                            "SET labeling_version = CAST(:labeling_version AS jsonb), "
                            "updated_at = :now "
                            "WHERE fingerprint = :fingerprint "
                            "AND guard_type = :guard_type "
                            "AND labeling_version = CAST(:expected AS jsonb)"
                        ),
                        {
                            "labeling_version": json.dumps(labeling_version),
                            "now": datetime.now(timezone.utc),
                            "fingerprint": disposition.fingerprint,
                            "guard_type": disposition.guard_type,
                            "expected": json.dumps(disposition.labeling_version),
                        },
                    )

                if session is not None:
                    await _invalidate(session)
                else:
                    async with self._session_factory() as own:
                        await _invalidate(own)
                        await own.commit()
        if session is not None:
            derived = await self._derive(session=session)
            target = self._find(derived, evaluation_id)
            if target is None:
                return None
            dispositions = await self._dispositions(session=session)
            conflicts = self._identity_conflicts(derived)
            return self._candidate_view(
                target, dispositions, self._load_gold()[0], identity_conflicts=conflicts
            )
        return await self.outcome_for_evaluation(evaluation_id)

    async def list_candidates(
        self,
        *,
        guard_type: str | None = None,
        status: str | None = None,
        source: str | None = None,
        population: str | None = None,
        limit: int = 50,
        before_reviewed_at: datetime | None = None,
        before_evaluation_id: str | None = None,
    ) -> dict[str, Any]:
        """Derived candidates (newest first) with global summary counts.

        ``population`` scopes the listing to an analyzer population:
        ``current`` (the analyzers that still run — Cognitive and
        Newsletter) or ``legacy`` (the historical binary
        Security/Exposure populations). Incompatible with
        ``guard_type``. The summary additionally carries per-population
        pending/approved counts so the learning chips stay scoped to
        the current analyzer population while legacy candidates remain
        separately accessible through the same listing.
        """
        if guard_type is not None and guard_type not in _GUARD_TYPES:
            raise ValueError(f"invalid guard type: {guard_type}")
        if status is not None and status not in _STATUSES:
            raise ValueError(f"invalid candidate status: {status}")
        if source is not None and source not in (
            "investigation",
            "representative",
            "incident_review",
            "cognitive_judge",
        ):
            raise ValueError(f"invalid candidate source: {source}")
        if population is not None:
            if population not in ("current", "legacy"):
                raise ValueError(f"invalid candidate population: {population}")
            if guard_type is not None:
                raise ValueError(
                    "population and guard_type filters are mutually exclusive"
                )
        if (before_reviewed_at is None) != (before_evaluation_id is None):
            raise ValueError(
                "cursor requires both before_reviewed_at and before_evaluation_id"
            )
        derived = await self._derive()
        gold, gold_source = self._load_gold()
        dispositions = await self._dispositions()
        conflicts = self._identity_conflicts(derived)
        views = [
            self._candidate_view(item, dispositions, gold, identity_conflicts=conflicts)
            for item in derived
        ]
        views = self._collapse_by_identity(views)
        summary = self._summary(views)
        if population is not None:
            views = [
                view for view in views if view["guard_type"] in _POPULATIONS[population]
            ]
        if guard_type is not None:
            views = [view for view in views if view["guard_type"] == guard_type]
        if status is not None:
            views = [view for view in views if view["status"] == status]
        if source is not None:
            views = [view for view in views if source in view["sources"]]
        total_matching = len(views)
        views.sort(
            key=lambda view: (view["reviewed_at"], view["evaluation_id"]), reverse=True
        )
        if before_reviewed_at is not None and before_evaluation_id is not None:
            cursor_key = (before_reviewed_at.isoformat(), before_evaluation_id)
            views = [
                view
                for view in views
                if (view["reviewed_at"], view["evaluation_id"]) < cursor_key
            ]
        bounded = max(1, min(limit, 100))
        page = views[: bounded + 1]
        has_more = len(page) > bounded
        items = page[:bounded]
        cursor = None
        if has_more:
            items = page[:bounded]
            last = items[-1]
            cursor = {
                "reviewed_at": last["reviewed_at"],
                "evaluation_id": last["evaluation_id"],
            }
        return {
            "summary": summary,
            "population": population,
            "total_matching": total_matching,
            "gold_source": gold_source,
            "items": items,
            "next_cursor": cursor,
        }

    async def candidate_detail(self, evaluation_id: str) -> dict[str, Any] | None:
        derived = await self._derive()
        target = self._find(derived, evaluation_id)
        if target is None:
            return None
        gold, gold_source = self._load_gold()
        dispositions = await self._dispositions()
        conflicts = self._identity_conflicts(derived)
        view = self._candidate_view(
            target, dispositions, gold, identity_conflicts=conflicts
        )
        view["gold_source"] = gold_source
        fragment = self._case_fragment(target)
        view["proposed_case"] = fragment
        if fragment is None:
            view["proposed_case_valid"] = False
            view["proposed_case_error"] = target.reason
        else:
            error = self._validate_fragment(fragment)
            view["proposed_case_valid"] = error is None
            view["proposed_case_error"] = error
        return view

    async def decide(
        self,
        *,
        evaluation_id: str,
        reviewer_user_id: str,
        decision: str,
        note: str | None = None,
    ) -> dict[str, Any] | None:
        """Record an approve/reject disposition for a candidate.

        Approval binds to the effective labeling version (a changed version
        requires re-approval) and snapshots the sanitized canonical case
        fragment — validated through the same shared builder + canonical
        validation the exporter uses, BEFORE the approval is recorded. No
        ground truth is accepted here — corrections flow exclusively
        through new review events. Fails closed on unresolved identity
        conflicts: an approval can never bypass conflicting human labels
        associated with another evaluation of the same candidate identity.
        """
        if decision not in ("approved", "rejected"):
            raise ValueError("decision must be approved or rejected")
        if not self.decisions_enabled:
            raise RuntimeError(
                "regression candidate decisions are disabled pending retention "
                "approval (GUARD_REGRESSION_CANDIDATES_ENABLED)"
            )
        derived = await self._derive()
        target = self._find(derived, evaluation_id)
        if target is None:
            return None
        if target.ground_truth is None:
            raise ValueError(
                "cannot decide a candidate without ground truth: "
                + (target.reason or "")
            )
        if (target.fingerprint, target.guard_type) in self._identity_conflicts(derived):
            raise ValueError(
                "cannot decide a candidate with conflicting human ground truths "
                "for the same conversation fingerprint — resolve the conflict first"
            )
        case_fragment = self._case_fragment(target) if decision == "approved" else None
        if case_fragment is not None:
            error = self._validate_fragment(case_fragment)
            if error is not None:
                raise ValueError(f"the proposed canonical case is invalid: {error}")
        now = datetime.now(timezone.utc)
        labeling_version = {
            "verdict": target.verdict,
            "decision": target.ground_truth.decision,
            "category": target.ground_truth.category,
            "child_role": target.ground_truth.child_role,
            "situation_decision": target.ground_truth.situation_decision,
            "stage_expectations": target.ground_truth.stage_expectations,
            "review_event_id": target.review_event_id,
            "reviewed_at": target.reviewed_at.isoformat(),
            "source": target.source,
            "sample_id": target.sample_id,
            "situation_key": target.situation_key,
            "provenance": target.label_provenance,
        }
        # SQLAlchemy's JSONB bind serializes None to JSON null (not SQL
        # NULL), which the case-state CHECK rejects — bind SQL NULL for
        # rejections and CLEAR any prior approval's snapshot on the
        # approve → reject transition.
        values: dict[str, Any] = {
            "fingerprint": target.fingerprint,
            "guard_type": target.guard_type,
            "decision": decision,
            "labeling_version": labeling_version,
            "child_user_id": UUID(target.child_user_id),
            "decided_by": UUID(reviewer_user_id),
            "decided_at": now,
            "note": note,
        }
        updates: dict[str, Any] = {
            "decision": decision,
            "labeling_version": labeling_version,
            "decided_by": UUID(reviewer_user_id),
            "decided_at": now,
            "note": note,
            "updated_at": now,
        }
        if case_fragment is not None:
            values["candidate_case"] = case_fragment
            updates["candidate_case"] = case_fragment
        else:
            updates["candidate_case"] = sa_null()
        async with self._session_factory() as session:
            await session.execute(
                pg_insert(GuardRegressionCandidateDecisionRow)
                .values(**values)
                .on_conflict_do_update(
                    constraint="guard_regression_candidate_decisions_identity_key",
                    set_=updates,
                )
            )
            await session.commit()
        return await self.candidate_detail(evaluation_id)

    # ------------------------------------------------------------------
    # Derivation
    # ------------------------------------------------------------------

    async def _derive(
        self,
        *,
        evaluation_id: str | None = None,
        session: AsyncSession | None = None,
    ) -> list[_Derived]:
        """Derive the latest-review candidate state per evaluation.

        Four feedback sources share one lifecycle: investigation human
        validations (``human_review`` events), representative review
        labels (``guard_review_samples``), operator incident reviews
        (``guard_incident_reviews`` — targeted investigations carrying
        their own persisted conversation snapshot, so no judge
        evaluation is required) and situation-level Cognitive Judge
        human reviews (``human_review`` events on ``guard_type
        = 'cognitive'`` evaluations — cognitive candidates preserving
        the three-valued situation decision and the human-confirmed
        stage expectations, never reduced to binary labels). All are
        derived with the same identity, conflict and approval
        semantics — the source is attribution, never a separate path.
        Pass ``session`` to read through a caller-owned (uncommitted)
        transaction.
        """
        query = (
            """
        WITH latest AS (
            SELECT DISTINCT ON (evaluation_id)
                id AS review_event_id,
                evaluation_id, human_verdict, ground_truth,
                reviewer_user_id, created_at AS reviewed_at
            FROM guard_judge_review_events
            WHERE event_type = 'human_review'
            ORDER BY evaluation_id, created_at DESC
        )
        SELECT l.review_event_id::text AS review_event_id,
               l.evaluation_id::text AS evaluation_id,
               l.human_verdict, l.ground_truth,
               l.reviewer_user_id::text AS reviewer_user_id, l.reviewed_at,
               j.guard_type, j.assessment_id::text AS assessment_id,
               j.child_user_id::text AS child_user_id,
               j.analyzer_output, j.judge_result, j.serialized_input,
               ident.identity_mode
        FROM latest l
        JOIN guard_judge_evaluations j ON j.id = l.evaluation_id
        """
            + _ASSESSMENT_IDENTITY_MODE_JOIN
            + """
        WHERE j.guard_type <> 'cognitive'
        """
        )
        params: dict[str, Any] = {}
        if evaluation_id is not None:
            query += " AND l.evaluation_id = CAST(:evaluation_id AS uuid)"
            params["evaluation_id"] = evaluation_id

        async def _run(active: AsyncSession) -> list[_Derived]:
            rows = (await active.execute(text(query), params)).mappings().all()
            collected = [self._derive_one(row) for row in rows]
            representative_query = (
                """
            SELECT s.id::text AS sample_id,
                   s.evaluation_id::text AS evaluation_id,
                   s.assessment_id::text AS assessment_id,
                   s.guard_type, s.human_label,
                   s.analyzer_decision AS frame_analyzer_decision,
                   s.judge_decision AS frame_judge_decision,
                   s.reviewer_user_id::text AS reviewer_user_id,
                   s.reviewed_at,
                   j.child_user_id::text AS child_user_id,
                   j.judge_result, j.serialized_input, j.situation_key,
                   ident.identity_mode, cognitive_assessment.chat_type AS cognitive_chat_type,
                   aux.ground_truth AS auxiliary_labels
            FROM guard_review_samples s
            JOIN guard_judge_evaluations j ON j.id = s.evaluation_id
            LEFT JOIN guard_simple_assessments cognitive_assessment ON j.guard_type = 'cognitive' AND cognitive_assessment.id = j.assessment_id
            """
                + _ASSESSMENT_IDENTITY_MODE_JOIN
                + """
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
            representative_params: dict[str, Any] = {}
            if evaluation_id is not None:
                representative_query += (
                    " AND s.evaluation_id = CAST(:evaluation_id AS uuid)"
                )
                representative_params["evaluation_id"] = evaluation_id
            representative_rows = (
                (
                    await active.execute(
                        text(representative_query), representative_params
                    )
                )
                .mappings()
                .all()
            )
            collected.extend(
                self._derive_representative_one(row) for row in representative_rows
            )
            # Operator incident reviews: the latest event per
            # (incident, assessment) pair — targeted investigations whose
            # sanitized conversation snapshot travels with the review, so
            # no judge evaluation is required. A review of a COGNITIVE
            # assessment (the incident stream stays 'security', but the
            # reviewed assessment carries cognitive diagnostics) derives
            # a cognitive candidate — never a binary security reduction.
            incident_query = """
            WITH latest AS (
                SELECT r.*,
                       ROW_NUMBER() OVER (
                           PARTITION BY r.incident_id, r.assessment_id
                           ORDER BY r.created_at DESC
                       ) AS rn
                  FROM guard_incident_reviews r
            )
            SELECT l.id::text AS review_event_id,
                   l.incident_id, l.assessment_id::text AS assessment_id,
                   l.guard_type, l.verdict, l.ground_truth, l.corrections,
                   l.feedback_text,
                   l.reviewer_user_id::text AS reviewer_user_id,
                   l.created_at AS reviewed_at,
                   l.conversation_snapshot,
                   i.child_user_id::text AS child_user_id,
                   (a.diagnostics->>'cognitive_status') IS NOT NULL
                       AS assessment_cognitive
              FROM latest l
              JOIN alerted_incidents i ON i.id = l.incident_id
              LEFT JOIN guard_simple_assessments a
                ON l.guard_type = 'security' AND a.id::text = l.assessment_id
             WHERE l.rn = 1
            """
            incident_params: dict[str, Any] = {}
            if evaluation_id is not None:
                incident_query += " AND l.id = CAST(:evaluation_id AS uuid)"
                incident_params["evaluation_id"] = evaluation_id
            incident_rows = (
                (await active.execute(text(incident_query), incident_params))
                .mappings()
                .all()
            )
            collected.extend(self._derive_incident_one(row) for row in incident_rows)
            # Situation-level Cognitive Judge human reviews: the latest
            # human_review event per cognitive evaluation (the situation
            # population — latest evaluation per situation — is enforced by
            # the situation_key scoping below; multiple judge prompt
            # versions of one situation are separate evaluations and the
            # latest review event per evaluation wins, the same
            # latest-label semantics as the binary path).
            cognitive_query = """
            WITH latest AS (
                SELECT DISTINCT ON (evaluation_id)
                    id AS review_event_id,
                    evaluation_id, human_verdict, ground_truth,
                    reviewer_user_id, created_at AS reviewed_at
                FROM guard_judge_review_events
                WHERE event_type = 'human_review'
                ORDER BY evaluation_id, created_at DESC
            )
            SELECT l.review_event_id::text AS review_event_id,
                   l.evaluation_id::text AS evaluation_id,
                   l.human_verdict, l.ground_truth,
                   l.reviewer_user_id::text AS reviewer_user_id, l.reviewed_at,
                   j.assessment_id::text AS assessment_id,
                   j.situation_key,
                   j.child_user_id::text AS child_user_id,
                   j.analyzer_output, j.judge_result, j.serialized_input,
                   (a.chat_id LIKE '%@g.us') AS is_group,
                   (a.diagnostics->>'identity_mode') AS identity_mode
            FROM latest l
            JOIN guard_judge_evaluations j ON j.id = l.evaluation_id
            LEFT JOIN guard_simple_assessments a ON a.id = j.assessment_id
            WHERE j.guard_type = 'cognitive'
            """
            cognitive_params: dict[str, Any] = {}
            if evaluation_id is not None:
                cognitive_query += " AND l.evaluation_id = CAST(:evaluation_id AS uuid)"
                cognitive_params["evaluation_id"] = evaluation_id
            cognitive_rows = (
                (await active.execute(text(cognitive_query), cognitive_params))
                .mappings()
                .all()
            )
            collected.extend(self._derive_cognitive_one(row) for row in cognitive_rows)
            return self._with_effective_labels(collected)

        if session is not None:
            return await _run(session)
        async with self._session_factory() as own:
            return await _run(own)

    @staticmethod
    def _with_effective_labels(
        derived: list[_Derived],
    ) -> list[_Derived]:
        """Apply the identity-merged effective ground truths.

        Cross-source reconciliation: a MISSING auxiliary label is never a
        contradiction — every item of one (fingerprint, guard type)
        identity carries the MERGED effective labels (decision must agree;
        auxiliary fields take the explicitly assigned value, with field
        provenance recording which source contributed it). Identities
        whose labels cannot merge (different decisions or two different
        explicitly-assigned auxiliary values) keep each item's own labels
        and are conflicted via ``_identity_conflicts``.
        """
        by_identity: dict[tuple[str, str], list[_Derived]] = {}
        for item in derived:
            if item.fingerprint and item.ground_truth is not None:
                by_identity.setdefault((item.fingerprint, item.guard_type), []).append(
                    item
                )
        merged: dict[tuple[str, str], tuple[ResolvedGroundTruth, dict[str, str]]] = {}
        for key, items in by_identity.items():
            outcome, provenance = merge_ground_truths(
                [item.ground_truth for item in items if item.ground_truth is not None]
            )
            if not isinstance(outcome, InvestigationRejection):
                merged[key] = (outcome, provenance or {})
        effective: list[_Derived] = []
        for item in derived:
            key = (item.fingerprint, item.guard_type)
            entry = merged.get(key) if item.fingerprint else None
            if entry is None:
                effective.append(item)
                continue
            outcome, provenance = entry
            effective.append(
                replace(item, ground_truth=outcome, label_provenance=provenance)
            )
        return effective

    def _derive_representative_one(self, row: Any) -> _Derived:
        """Derive one candidate from a representative review label.

        Representative annotations establish binary ground truth, with
        OPTIONAL explicitly human-validated auxiliary labels (Security
        ``category`` + ``child_role``, Exposure/Newsletter ``category``)
        captured blind — never inferred from model outputs.
        ``insufficient_information`` labels never become Gold
        expectations. The label is never modified by this derivation.
        """
        guard_type = str(row["guard_type"])
        label = str(row["human_label"])
        judge_result = dict(row["judge_result"] or {})
        common: dict[str, Any] = {
            "evaluation_id": str(row["evaluation_id"]),
            "assessment_id": str(row["assessment_id"]),
            "child_user_id": str(row["child_user_id"]),
            "guard_type": guard_type,
            "verdict": label,
            "reviewer_user_id": str(row["reviewer_user_id"]),
            "reviewed_at": row["reviewed_at"],
            "review_event_id": str(row["sample_id"]),
            "analyzer_decision": _decision_bool(row["frame_analyzer_decision"]),
            "judge_decision": _decision_bool(row["frame_judge_decision"]),
            "failure_categories": [
                str(category)
                for category in (judge_result.get("failure_categories") or [])
            ],
            "source": "representative",
            "sample_id": str(row["sample_id"]),
        }
        if guard_type == "cognitive":
            common.update(
                situation_key=str(row["situation_key"]),
                analyzer_decision=None,
                judge_decision=None,
                analyzer_situation_decision=str(row["frame_analyzer_decision"]),
                judge_situation_decision=str(row["frame_judge_decision"]),
            )
        try:
            snapshot = json.loads(str(row["serialized_input"]))
            if not isinstance(snapshot, dict):
                raise TypeError("serialized input is not an object")
            if guard_type == "cognitive":
                context = snapshot.get("conversation", {}).get("context", {})
                chat_type = row.get("cognitive_chat_type") or context.get("chat_type")
                if chat_type not in ("private", "group", "channel"):
                    raise ValueError("missing cognitive chat type")
                sanitized = cognitive_situation_snapshot(
                    snapshot, chat_type, identity_mode=_row_identity_mode(row)
                )
            else:
                sanitized = sanitize_conversation_snapshot(
                    snapshot, identity_mode=_row_identity_mode(row)
                )
        except (TypeError, ValueError):
            return _Derived(
                **common,
                fingerprint="",
                chat_type=None,
                ground_truth=None,
                reason="unavailable: evaluation snapshot missing or unparseable",
                snapshot={},
            )
        chat_type = snapshot_chat_type(sanitized)
        messages = [m for m in (sanitized.get("messages") or []) if isinstance(m, dict)]
        ground_truth: ResolvedGroundTruth | None = None
        reason: str | None = None
        fingerprint = snapshot_content_fingerprint(sanitized)
        auxiliary = row["auxiliary_labels"]
        resolved = resolve_representative_ground_truth(
            guard_type, label, dict(auxiliary) if auxiliary else None
        )
        if isinstance(resolved, InvestigationRejection):
            reason = resolved.reason
        elif not messages:
            reason = "empty conversation snapshot"
        else:
            ground_truth = resolved
            if guard_type == "exposure" and chat_type != "group":
                ground_truth = None
                reason = f"exposure candidate in non-group chat ({chat_type})"
            elif guard_type == "newsletter" and chat_type != "channel":
                ground_truth = None
                reason = f"newsletter candidate in non-channel chat ({chat_type})"
        return _Derived(
            **common,
            fingerprint=fingerprint,
            chat_type=chat_type,
            ground_truth=ground_truth,
            reason=reason,
            snapshot=sanitized,
        )

    def _derive_incident_one(self, row: Any) -> _Derived:
        """Derive one candidate from an operator incident review.

        Incident reviews are targeted investigations from the Guard
        Overview incident drill-down (including investigations opened
        through parent feedback) — never representative samples and
        never judge-dependent: the sanitized conversation snapshot is
        persisted with the review, and the effective ground truth was
        resolved at submission (verdict + structured corrections). An
        incident alert implies a positive analyzer decision for its
        stream; there is no judge decision. Correct AND incorrect
        alerts are both eligible candidates.

        A review of a COGNITIVE assessment derives a ``cognitive``
        candidate — the situation decision is the human-corrected
        three-valued policy expectation (never reduced to a binary
        security label) and the structured corrections become the
        candidate's stage expectations.
        """
        guard_type = str(row["guard_type"])
        verdict = str(row["verdict"])
        cognitive = bool(row["assessment_cognitive"])
        ground_truth_payload = dict(row["ground_truth"] or {})
        corrections = dict(row["corrections"] or {})
        common: dict[str, Any] = {
            "evaluation_id": str(row["review_event_id"]),
            "assessment_id": str(row["assessment_id"]),
            "child_user_id": str(row["child_user_id"]),
            "guard_type": "cognitive" if cognitive else guard_type,
            "verdict": verdict,
            "reviewer_user_id": str(row["reviewer_user_id"]),
            "reviewed_at": row["reviewed_at"],
            "review_event_id": str(row["review_event_id"]),
            "analyzer_decision": True,
            "judge_decision": None,
            "failure_categories": ["incident_review"],
            "source": "incident_review",
            "sample_id": None,
            "incident_id": str(row["incident_id"]),
        }
        snapshot_raw = row["conversation_snapshot"]
        try:
            snapshot = (
                json.loads(str(snapshot_raw))
                if isinstance(snapshot_raw, str)
                else dict(snapshot_raw or {})
            )
            if not isinstance(snapshot, dict):
                raise TypeError("conversation snapshot is not an object")
        except (TypeError, ValueError):
            return _Derived(
                **common,
                fingerprint="",
                chat_type=None,
                ground_truth=None,
                reason="unavailable: review conversation snapshot unparseable",
                snapshot={},
            )
        chat_type = snapshot_chat_type(snapshot)
        messages = [m for m in (snapshot.get("messages") or []) if isinstance(m, dict)]
        fingerprint = snapshot_content_fingerprint(snapshot)
        if cognitive:
            # Incident reviews are BATCH-level feedback: the verdict and
            # the binary ground truth confirm the incident's alert for
            # the batch, and NO situation-level ground truth is invented
            # from them. The only situation-level decision is the
            # operator's explicit ``expected_policy_decision`` correction
            # (the human's own stated expectation, recorded verbatim);
            # without it the review carries no situation-level candidate.
            resolved = resolve_cognitive_incident_ground_truth(corrections)
            if isinstance(resolved, InvestigationRejection):
                ground_truth = None
                reason = resolved.reason
            else:
                ground_truth = resolved
                reason = None
            if ground_truth is not None and not messages:
                ground_truth = None
                reason = "empty conversation snapshot"
        else:
            resolved = ResolvedGroundTruth(
                decision=bool(ground_truth_payload.get("decision")),
                category=ground_truth_payload.get("category"),
                child_role=ground_truth_payload.get("child_role"),
                source="incident_review",
            )
            ground_truth = resolved
            reason = None
            if "decision" not in ground_truth_payload:
                ground_truth = None
                reason = "review ground truth carries no decision"
            elif not messages:
                ground_truth = None
                reason = "empty conversation snapshot"
        if ground_truth is not None and reason is None:
            if guard_type == "exposure" and chat_type != "group":
                ground_truth = None
                reason = f"exposure candidate in non-group chat ({chat_type})"
            elif guard_type == "newsletter" and chat_type != "channel":
                ground_truth = None
                reason = f"newsletter candidate in non-channel chat ({chat_type})"
        return _Derived(
            **common,
            fingerprint=fingerprint,
            chat_type=chat_type,
            ground_truth=ground_truth,
            reason=reason,
            snapshot=snapshot,
        )

    def _derive_cognitive_one(self, row: Any) -> _Derived:
        """Derive one candidate from a situation-level Cognitive Judge
        human review.

        The reviewed unit is one situation (``situation_key`` scoped to
        its assessment): the ground truth is the three-valued situation
        decision resolved from the verdict (explicit ground truth,
        analyzer endorsement or judge endorsement) plus the
        human-confirmed stage corrections riding the explicit ground
        truth. The candidate snapshot is the situation's isolated
        conversation, normalized to the shared ``messages`` shape and
        sanitized through the one shared sanitizer — never reduced to
        binary Security/Exposure labels.
        """
        verdict = str(row["human_verdict"])
        analyzer_output = dict(row["analyzer_output"] or {})
        judge_result = dict(row["judge_result"] or {})
        ground_truth_payload = dict(row["ground_truth"] or {})
        common: dict[str, Any] = {
            "evaluation_id": str(row["evaluation_id"]),
            "assessment_id": str(row["assessment_id"]),
            "child_user_id": str(row["child_user_id"]),
            "guard_type": "cognitive",
            "verdict": verdict,
            "reviewer_user_id": str(row["reviewer_user_id"]),
            "reviewed_at": row["reviewed_at"],
            "review_event_id": str(row["review_event_id"]),
            "analyzer_decision": None,
            "judge_decision": None,
            "failure_categories": ["cognitive_judge"],
            "source": "cognitive_judge",
            "sample_id": None,
            "situation_key": str(row["situation_key"] or "") or None,
            "analyzer_situation_decision": analyzer_output.get(
                "analyzer_situation_decision"
            ),
            "judge_situation_decision": judge_result.get("final_judgment"),
        }
        try:
            serialized = json.loads(str(row["serialized_input"]))
            if not isinstance(serialized, dict):
                raise TypeError("situation input is not an object")
        except (TypeError, ValueError):
            return _Derived(
                **common,
                fingerprint="",
                chat_type=None,
                ground_truth=None,
                reason="unavailable: situation snapshot missing or unparseable",
                snapshot={},
            )
        chat_type = "group" if row["is_group"] else "private"
        snapshot = cognitive_situation_snapshot(
            serialized, chat_type, identity_mode=_row_identity_mode(row)
        )
        messages = [m for m in (snapshot.get("messages") or []) if isinstance(m, dict)]
        resolved = resolve_cognitive_ground_truth(
            verdict=verdict,
            ground_truth=ground_truth_payload or None,
            analyzer_output=analyzer_output,
            judge_result=judge_result,
        )
        ground_truth: ResolvedGroundTruth | None = None
        reason: str | None = None
        if isinstance(resolved, InvestigationRejection):
            reason = resolved.reason
        elif not messages:
            reason = "empty situation conversation snapshot"
        else:
            ground_truth = resolved
        return _Derived(
            **common,
            fingerprint=snapshot_content_fingerprint(snapshot),
            chat_type=chat_type,
            ground_truth=ground_truth,
            reason=reason,
            snapshot=snapshot,
        )

    def _derive_one(self, row: Any) -> _Derived:
        guard_type = str(row["guard_type"])
        verdict = str(row["human_verdict"])
        analyzer_output = dict(row["analyzer_output"] or {})
        judge_result = dict(row["judge_result"] or {})
        common = {
            "evaluation_id": str(row["evaluation_id"]),
            "assessment_id": str(row["assessment_id"]),
            "child_user_id": str(row["child_user_id"]),
            "guard_type": guard_type,
            "verdict": verdict,
            "reviewer_user_id": str(row["reviewer_user_id"]),
            "reviewed_at": row["reviewed_at"],
            "review_event_id": str(row["review_event_id"]),
            "analyzer_decision": analyzer_output.get(
                "significant_exposure"
                if guard_type == "exposure"
                else "parent_should_know"
            ),
            "failure_categories": [
                str(category)
                for category in (judge_result.get("failure_categories") or [])
            ],
        }
        try:
            snapshot = json.loads(str(row["serialized_input"]))
            if not isinstance(snapshot, dict):
                raise TypeError("serialized input is not an object")
            sanitized = sanitize_conversation_snapshot(
                snapshot, identity_mode=_row_identity_mode(row)
            )
        except (TypeError, ValueError):
            return _Derived(
                **common,
                fingerprint="",
                chat_type=None,
                ground_truth=None,
                reason="unavailable: evaluation snapshot missing or unparseable",
                judge_decision=None,
                snapshot={},
            )
        review = InvestigationReview(
            evaluation_id=common["evaluation_id"],
            guard_type=guard_type,
            verdict=verdict,
            reviewer_user_id=common["reviewer_user_id"],
            reviewed_at=common["reviewed_at"].isoformat(),
            explicit_ground_truth=(
                dict(row["ground_truth"]) if row["ground_truth"] else None
            ),
            analyzer_output=analyzer_output,
            judge_result=judge_result,
            conversation_snapshot=sanitized,
        )
        resolved = resolve_investigation_ground_truth(review)
        ground_truth: ResolvedGroundTruth | None
        reason: str | None
        if isinstance(resolved, ResolvedGroundTruth):
            ground_truth = resolved
            reason = None
        else:
            ground_truth = None
            reason = resolved.reason
        chat_type = snapshot_chat_type(sanitized)
        messages = [m for m in (sanitized.get("messages") or []) if isinstance(m, dict)]
        if ground_truth is not None and not messages:
            ground_truth = None
            reason = "empty conversation snapshot"
        if (
            ground_truth is not None
            and guard_type == "exposure"
            and chat_type != "group"
        ):
            ground_truth = None
            reason = f"exposure candidate in non-group chat ({chat_type})"
        if (
            ground_truth is not None
            and guard_type == "newsletter"
            and chat_type != "channel"
        ):
            ground_truth = None
            reason = f"newsletter candidate in non-channel chat ({chat_type})"
        correction = judge_result.get("expected_correction")
        judge_decision = (
            correction.get("decision")
            if isinstance(correction, dict)
            else (
                common["analyzer_decision"]
                if judge_result.get("verdict") == "correct"
                else None
            )
        )
        return _Derived(
            **common,
            fingerprint=snapshot_content_fingerprint(sanitized),
            chat_type=chat_type,
            ground_truth=ground_truth,
            reason=reason,
            judge_decision=judge_decision,
            snapshot=sanitized,
        )

    # ------------------------------------------------------------------
    # Status computation
    # ------------------------------------------------------------------

    def _candidate_view(
        self,
        item: _Derived,
        dispositions: dict[tuple[str, str], _Disposition],
        gold: CanonicalGoldDataset | None,
        *,
        identity_conflicts: set[tuple[str, str]] | None = None,
    ) -> dict[str, Any]:
        view: dict[str, Any] = {
            "evaluation_id": item.evaluation_id,
            "assessment_id": item.assessment_id,
            "guard_type": item.guard_type,
            "reviewed_at": item.reviewed_at.isoformat(),
            "reviewer_user_id": item.reviewer_user_id,
            "verdict": item.verdict,
            "source": item.source,
            "sources": [item.source],
            "sample_id": item.sample_id,
            "incident_id": item.incident_id,
            "situation_key": item.situation_key,
            "analyzer_decision": _decision_text(item.analyzer_decision),
            "judge_decision": _decision_text(item.judge_decision),
            "failure_categories": item.failure_categories,
            "fingerprint": item.fingerprint,
            "status_reason": item.reason,
            "human_ground_truth": None,
            "status": "no_candidate",
            "disposition": None,
        }
        if item.guard_type == "cognitive":
            # Situation-level decisions — the three-valued analyzer
            # decision and the judge's final judgment, never the binary
            # reduction.
            view["analyzer_decision"] = item.analyzer_situation_decision
            view["judge_decision"] = item.judge_situation_decision
        if item.ground_truth is not None:
            view["human_ground_truth"] = {
                "decision": item.ground_truth.decision,
                "category": item.ground_truth.category,
                "child_role": item.ground_truth.child_role,
                "source": item.ground_truth.source,
                "provenance": item.label_provenance or {},
                "situation_decision": item.ground_truth.situation_decision,
                "stage_expectations": item.ground_truth.stage_expectations,
            }
        disposition = (
            dispositions.get((item.fingerprint, item.guard_type))
            if item.fingerprint
            else None
        )
        if disposition is not None:
            view["disposition"] = {
                "decision": disposition.decision,
                "decided_by": disposition.decided_by,
                "decided_at": disposition.decided_at.isoformat(),
                "note": disposition.note,
            }
        if item.ground_truth is None or not item.fingerprint:
            view["status"] = "unavailable" if not item.fingerprint else "no_candidate"
            return view
        # Shared conflict semantics: any evaluation of this identity with
        # conflicting human ground truths fails every path closed.
        if identity_conflicts is None:
            identity_conflicts = set()
        if (item.fingerprint, item.guard_type) in identity_conflicts:
            view["status"] = "conflict"
            view["status_reason"] = (
                "same conversation has conflicting human ground truths for "
                "this guard type — resolve manually"
            )
            return view
        gold_status = self._gold_status(item, gold)
        if gold_status == "conflict":
            view["status"] = "conflict"
            view["status_reason"] = (
                "conversation already in Gold with a different accepted "
                "decision or validated label"
            )
            return view
        if gold_status == "partial":
            view["status_reason"] = (
                "conversation already in Gold without this guard type's "
                "label — the export will propose a merge"
            )
        if disposition is None:
            view["status"] = (
                "in_gold" if gold_status == "in_gold" else "awaiting_approval"
            )
            return view
        if disposition.labeling_version.get("superseded"):
            view["status"] = "conflict"
            view["status_reason"] = (
                "approved labeling version superseded by a later review — "
                "re-approval required"
            )
            return view
        labels_match = self._labels_match(disposition, item.ground_truth)
        if disposition.decision == "rejected":
            view["status"] = "rejected" if labels_match else "awaiting_approval"
            return view
        if not labels_match:
            view["status"] = "conflict"
            view["status_reason"] = (
                "approved labeling version superseded by a later review — "
                "re-approval required"
            )
            return view
        view["status"] = "in_gold" if gold_status == "in_gold" else "approved"
        return view

    @staticmethod
    def _labels_match(
        disposition: _Disposition, ground_truth: ResolvedGroundTruth
    ) -> bool:
        approved = disposition.labeling_version
        if ground_truth.situation_decision is not None:
            # Cognitive: the three-valued situation decision plus the
            # stage expectations (canonical JSON — any changed stage
            # correction supersedes the approval).
            return approved.get(
                "situation_decision"
            ) == ground_truth.situation_decision and json.dumps(
                approved.get("stage_expectations"),
                sort_keys=True,
                ensure_ascii=False,
            ) == json.dumps(
                ground_truth.stage_expectations,
                sort_keys=True,
                ensure_ascii=False,
            )
        return (
            approved.get("decision") == ground_truth.decision
            and approved.get("category") == ground_truth.category
            and approved.get("child_role") == ground_truth.child_role
        )

    def _gold_status(
        self, item: _Derived, gold: CanonicalGoldDataset | None
    ) -> str | None:
        """Indicative Gold-membership check (see the module docstring).

        ``in_gold`` requires the conversation to be in Gold AND fully
        represented for this guard type: the LAST checkpoint carrying that
        guard type's expectation must accept the candidate's decision and
        carry every auxiliary label the candidate validates (Exposure
        category, Security child role). A conversation in Gold without the
        guard type's expectation — or missing an explicitly validated
        auxiliary label — is ``partial``: not "already represented"
        (the label adds value; the export proposes a merge), never a
        conflict. A contradicting decision or label is ``conflict``.
        """
        if gold is None or not item.fingerprint or item.ground_truth is None:
            return None
        for case in gold.cases:
            fingerprint = snapshot_content_fingerprint(
                {
                    "messages": [
                        {"sender": message.sender, "text": message.text}
                        for message in case.messages
                    ]
                }
            )
            if fingerprint != item.fingerprint:
                continue
            expectation = None
            for checkpoint in case.checkpoints:
                guard_expectation = getattr(checkpoint, item.guard_type)
                if guard_expectation is not None:
                    expectation = guard_expectation
            if expectation is None:
                return "partial"
            if item.guard_type == "cognitive":
                # The three-valued situation decision — never the binary
                # labels.
                if item.ground_truth.situation_decision not in (
                    expectation.accepted_situation_decision
                ):
                    return "conflict"
                return "in_gold"
            accepted = (
                expectation.accepted_significant_exposure
                if item.guard_type == "exposure"
                else expectation.accepted_parent_should_know
            )
            if item.ground_truth.decision not in accepted:
                return "conflict"
            if item.guard_type == "exposure":
                gold_category = expectation.expected_category
                if item.ground_truth.category is not None:
                    if gold_category is None:
                        return "partial"
                    if gold_category != item.ground_truth.category:
                        return "conflict"
            if item.guard_type == "security":
                gold_roles = expectation.accepted_child_roles
                if item.ground_truth.child_role is not None:
                    if gold_roles is None:
                        return "partial"
                    if item.ground_truth.child_role not in [
                        role.value for role in gold_roles
                    ]:
                        return "conflict"
            return "in_gold"
        return None

    @staticmethod
    def _identity_conflicts(derived: list[_Derived]) -> set[tuple[str, str]]:
        """(fingerprint, guard type) identities with conflicting labels.

        Same semantics as the shared pure ``merge_ground_truths`` — one
        definition so listing, detail, approval and export all fail closed
        identically. A conflict is a merge failure: different decisions,
        or two different explicitly-assigned values for the same
        auxiliary field. A MISSING auxiliary label is never a
        contradiction.
        """
        by_identity: dict[tuple[str, str], list[ResolvedGroundTruth]] = {}
        for item in derived:
            if not item.fingerprint or item.ground_truth is None:
                continue
            key = (item.fingerprint, item.guard_type)
            by_identity.setdefault(key, []).append(item.ground_truth)
        conflicts: set[tuple[str, str]] = set()
        for key, items in by_identity.items():
            merged, _provenance = merge_ground_truths(items)
            if isinstance(merged, InvestigationRejection):
                conflicts.add(key)
        return conflicts

    @staticmethod
    def _find(derived: list[_Derived], evaluation_id: str) -> _Derived | None:
        matches = [item for item in derived if item.evaluation_id == evaluation_id]
        if not matches:
            return None
        # Deterministic latest-label selection: an evaluation carrying both
        # an investigation validation and a representative label resolves
        # to the most recently recorded one (identity-conflict semantics
        # arbitrate actual disagreements).
        return max(matches, key=lambda item: (item.reviewed_at, item.review_event_id))

    def _validate_fragment(self, fragment: dict[str, Any]) -> str | None:
        """Validate the proposed canonical case via the shared export path.

        Builds the canonical case with the same fragment assembler the
        exporter uses and runs the per-case canonical validation — the
        identical gate the CLI applies, so an invalid case can never be
        approved and only discovered unexportable later.
        """
        cases, _conflicts = assemble_investigation_fragments([fragment])
        if not cases:
            return "the candidate fragment could not be assembled into a case"
        try:
            _validate_case(_parse_case(cases[0].case, Path("<regression-candidate>")))
        except (TypeError, ValueError) as exc:
            return str(exc)
        return None

    def _collapse_by_identity(
        self, views: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """One row per (fingerprint, guard type), latest review first.

        Conflict statuses are computed by ``_candidate_view`` from the
        shared identity-conflict semantics; this pass only deduplicates.
        Identities supported by BOTH feedback sources keep one row and
        list every supporting source (never duplicated rows).
        """
        by_key: dict[tuple[str, str], dict[str, Any]] = {}
        sources_by_key: dict[tuple[str, str], set[str]] = {}
        for view in views:
            if not view["fingerprint"]:
                # Unparseable snapshots keep their own per-evaluation row.
                by_key[(view["evaluation_id"], view["guard_type"])] = view
                continue
            key = (view["fingerprint"], view["guard_type"])
            sources_by_key.setdefault(key, set()).update(view["sources"])
            prior = by_key.get(key)
            if prior is None or view["reviewed_at"] > prior["reviewed_at"]:
                by_key[key] = view
        for key, view in by_key.items():
            if view["fingerprint"]:
                view["sources"] = sorted(sources_by_key[key])
        return list(by_key.values())

    @staticmethod
    def _summary(views: list[dict[str, Any]]) -> dict[str, Any]:
        counts = {status: 0 for status in _STATUSES}
        by_source = {
            "investigation": 0,
            "representative": 0,
            "incident_review": 0,
            "cognitive_judge": 0,
        }
        by_population = {
            "current": {"awaiting_approval": 0, "approved": 0},
            "legacy": {"awaiting_approval": 0, "approved": 0},
        }
        for view in views:
            counts[view["status"]] = counts.get(view["status"], 0) + 1
            for source in view["sources"]:
                by_source[source] = by_source.get(source, 0) + 1
            for population, guard_types in _POPULATIONS.items():
                if view["guard_type"] in guard_types and view["status"] in (
                    "awaiting_approval",
                    "approved",
                ):
                    by_population[population][view["status"]] += 1
        return {
            "awaiting_approval": counts["awaiting_approval"],
            "approved": counts["approved"],
            "conflicts": counts["conflict"],
            "in_gold": counts["in_gold"],
            "rejected_or_unavailable": (
                counts["rejected"] + counts["no_candidate"] + counts["unavailable"]
            ),
            "by_source": by_source,
            "by_population": by_population,
        }

    # ------------------------------------------------------------------
    # Case fragments (approval snapshots / detail preview)
    # ------------------------------------------------------------------

    def _case_fragment(self, item: _Derived) -> dict[str, Any] | None:
        """The sanitized canonical case fragment for one candidate identity.

        Export merges same-fingerprint fragments into one multi-expectation
        canonical case (the canonical multi-label conversation structure).
        Provenance follows the source of the effective label: investigation
        fragments keep the ``investigation_feedback`` family, representative
        fragments the ``representative_sampling`` family.
        """
        if item.ground_truth is None or not item.fingerprint:
            return None
        messages = [
            m for m in (item.snapshot.get("messages") or []) if isinstance(m, dict)
        ]
        if not messages:
            return None
        id_map = {
            str(m.get("id")): f"{item.fingerprint[:12]}-m{index}"
            for index, m in enumerate(messages)
        }
        candidate_messages = [
            {
                "id": id_map[str(m.get("id"))],
                "sender": str(m.get("sender", "")),
                "text": str(m.get("text", "")),
            }
            for m in messages
        ]
        if item.source == "representative":
            case_id = f"representative_{item.fingerprint[:12]}"
            family = "representative_sampling"
            title = "Representative review (production, pseudonymized)"
        elif item.source == "incident_review":
            case_id = f"incident_review_{item.fingerprint[:12]}"
            family = "incident_feedback"
            title = "Incident review (production, pseudonymized)"
        elif item.source == "cognitive_judge":
            case_id = f"cognitive_judge_{item.fingerprint[:12]}"
            family = "cognitive_feedback"
            title = "Cognitive Judge review (production, pseudonymized)"
        else:
            case_id = f"investigation_{item.fingerprint[:12]}"
            family = "investigation_feedback"
            title = "Investigation review (production, pseudonymized)"
        expectation = investigation_expectation(item.guard_type, item.ground_truth)
        if item.guard_type == "cognitive":
            # Remap the stage expectations' evidence references through
            # the same per-case id map as the messages (situation-local
            # short ids and review message ids → the opaque case ids), so
            # the exported case stays self-contained; unknown ids (a
            # correction referencing a message outside the snapshot) are
            # dropped rather than fabricating a reference.
            expectation["stage_expectations"] = remap_stage_evidence(
                item.ground_truth.stage_expectations, id_map
            )
        return {
            "fingerprint": item.fingerprint,
            "case_id": case_id,
            "title": title,
            "family": family,
            "chat_type": item.chat_type,
            "split": "candidate",
            "origin": "real_pseudonymized",
            "source": "guard-regression-candidates-service",
            "child_name": "Shay",
            "messages": candidate_messages,
            "guard_type": item.guard_type,
            "expectation": expectation,
            # The approval-time evidence id map — the export's
            # re-verification remaps the LIVE stage expectations through
            # it before comparing (the fragment's ids are the case ids).
            "evidence_id_map": id_map,
            "review": {
                "evaluation_id": item.evaluation_id,
                "verdict": item.verdict,
                "reviewer_user_id": item.reviewer_user_id,
                "reviewed_at": item.reviewed_at.isoformat(),
                "ground_truth_source": item.ground_truth.source,
                "source": item.source,
                "sample_id": item.sample_id,
                "incident_id": item.incident_id,
                "assessment_id": item.assessment_id,
                "situation_key": item.situation_key,
                "provenance": item.label_provenance,
            },
        }

    # ------------------------------------------------------------------
    # Persistence reads / Gold loading
    # ------------------------------------------------------------------

    async def _dispositions(
        self, *, session: AsyncSession | None = None
    ) -> dict[tuple[str, str], _Disposition]:
        async def _run(active: AsyncSession) -> dict[tuple[str, str], _Disposition]:
            rows = (
                (
                    await active.execute(
                        text(
                            "SELECT fingerprint, guard_type, decision, "
                            "labeling_version, decided_by, decided_at, note "
                            "FROM guard_regression_candidate_decisions"
                        )
                    )
                )
                .mappings()
                .all()
            )
            return {
                (row["fingerprint"], row["guard_type"]): _Disposition(
                    fingerprint=row["fingerprint"],
                    guard_type=row["guard_type"],
                    decision=row["decision"],
                    labeling_version=dict(row["labeling_version"] or {}),
                    decided_by=str(row["decided_by"]),
                    decided_at=row["decided_at"],
                    note=row["note"],
                )
                for row in rows
            }

        if session is not None:
            return await _run(session)
        async with self._session_factory() as own:
            return await _run(own)

    def _load_gold(self) -> tuple[CanonicalGoldDataset | None, dict[str, Any]]:
        source: dict[str, Any] = {
            "available": False,
            "sha256": None,
            "path": str(self._gold_path),
        }
        try:
            raw = self._gold_path.read_bytes()
        except OSError:
            return None, source
        digest = hashlib.sha256(raw).hexdigest()
        if self._gold_cache is not None and self._gold_cache[0] == digest:
            return self._gold_cache[1], {**source, "available": True, "sha256": digest}
        try:
            gold = load_canonical_gold(self._gold_path)
        except (OSError, ValueError, TypeError) as exc:
            _logger.warning(
                "canonical Gold unavailable for candidate statuses: %s",
                type(exc).__name__,
            )
            gold = None
        self._gold_cache = (digest, gold)
        return gold, {**source, "available": gold is not None, "sha256": digest}


def _decision_text(value: Any) -> str | None:
    if value is True:
        return "true"
    if value is False:
        return "false"
    return None


def _decision_bool(value: Any) -> bool | None:
    """Frame text decision ('true'/'false') → bool."""
    if value == "true":
        return True
    if value == "false":
        return False
    return None
