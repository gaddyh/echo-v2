"""Promote reviewed parent-feedback annotations into canonical Gold candidates.

Retrieves ACTUAL human annotations from the dedicated LangSmith annotation
queue (never inferred labels), validates completeness, evidence and
privacy eligibility, and generates canonical-schema-compatible candidate
cases — a proposed diff for human review. Never mutates canonical Gold
and never uploads anything: ``scripts/sync_guard_datasets.py`` remains
the single synchronization mechanism after a human merges approved
candidates.

Privacy invariants:

* Candidates from production reviews are always ``origin:
  real_pseudonymized`` — never classified as synthetic to bypass the
  canonical upload-restriction gates.
* Message IDs are re-mapped to opaque per-case IDs; reviewer evidence
  references are translated through the same mapping and validated
  against the original snapshot.
* Only ``exact``/``verified`` snapshot completeness may become Gold;
  ``incomplete`` cases are rejected explicitly.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Protocol

from echo_v2.domain.guard_exposure import ExposureCategory
from echo_v2.domain.guard_newsletter import NewsletterCategory
from echo_v2.domain.guard_parent_feedback_review import REVIEW_SCHEMA_VERSION
from echo_v2.domain.guard_simple import ChildRole, SecurityCategory
from echo_v2.evals.canonical import (
    CANONICAL_SCHEMA_VERSION,
    CanonicalGoldDataset,
    _parse_case,
    validate_canonical_dataset,
)
from echo_v2.services.guard_parent_feedback_review_payload import (
    snapshot_chat_type,
    snapshot_content_fingerprint,
)

__all__ = [
    "ExportLangSmithClient",
    "ExportReport",
    "InvestigationRejection",
    "InvestigationReview",
    "QueueAnnotation",
    "ResolvedGroundTruth",
    "assemble_investigation_fragments",
    "build_export_report",
    "build_investigation_export_report",
    "cognitive_situation_snapshot",
    "dump_proposal",
    "fetch_completed_annotations",
    "incident_review_stage_expectations",
    "investigation_expectation",
    "investigation_identity_conflicts",
    "merge_ground_truths",
    "normalize_cognitive_stage_expectations",
    "remap_stage_evidence",
    "resolve_cognitive_ground_truth",
    "resolve_cognitive_incident_ground_truth",
    "resolve_investigation_ground_truth",
    "resolve_representative_ground_truth",
    "validate_candidates_against_gold",
    "validate_cognitive_stage_corrections",
    "validate_explicit_ground_truth",
    "validate_representative_auxiliary_labels",
]

REVIEW_RUN_NAME = "guard-parent-feedback-review"

KEY_DECISION = "guard_feedback_correct_decision"
KEY_CHILD_ROLE = "guard_feedback_child_role"
KEY_FAILURE = "guard_feedback_failure_category"
KEY_EVIDENCE = "guard_feedback_evidence_message_ids"
KEY_RATIONALE = "guard_feedback_rationale"
KEY_DISPOSITION = "guard_feedback_disposition"

DECISION_LABELS = ("true", "false", "uncertain", "cannot_assess")
CHILD_ROLE_LABELS = ("target", "participant", "bystander", "unknown", "not_labeled")
DISPOSITION_LABELS = (
    "approve_gold_candidate",
    "product_issue",
    "needs_more_review",
    "dismiss",
)

# Only these completeness values may become Gold (see the payload module).
_GOLD_ELIGIBLE_COMPLETENESS = ("exact", "verified")

_FAMILY = "parent_feedback"
_SOURCE = "scripts/export_guard_feedback_candidates.py"


class _RunsResource(Protocol):
    """The SmithDB-backed run retrieval surface (async)."""

    async def retrieve(
        self,
        run_id: str,
        *,
        project_id: str,
        selects: Any = None,
        start_time: Any = None,
    ) -> Any: ...


class _AnnotationQueueItemsResource(Protocol):
    def list(
        self,
        queue_id: str,
        *,
        status: str,
        item_type: str | None = None,
        **kwargs: Any,
    ) -> Any: ...


class _AnnotationQueuesResource(Protocol):
    @property
    def items(self) -> _AnnotationQueueItemsResource: ...


class ExportLangSmithClient(Protocol):
    """The narrow LangSmith client surface the export needs.

    Queue listing uses the SmithDB-backed items API: items carry only the
    run's lookup keys, so each run is retrieved in full (the actual
    conversation messages, analyzer outputs and metadata) — never just
    its ID. Review completion maps to the ``archived`` item status.
    """

    def list_feedback(
        self,
        *,
        run_ids: list[str] | None = None,
        limit: int | None = None,
        **kwargs: Any,
    ) -> Iterable[Any]: ...

    @property
    def runs(self) -> _RunsResource: ...

    @property
    def annotation_queues(self) -> _AnnotationQueuesResource: ...


@dataclass(frozen=True)
class QueueAnnotation:
    """One completed queue run plus its human annotations."""

    run_id: str
    run_name: str
    inputs: dict[str, Any]
    outputs: dict[str, Any]
    metadata: dict[str, Any]
    feedback: dict[str, list[Any]]


@dataclass(frozen=True)
class CandidateCase:
    """One validated canonical candidate (canonical-schema case dict)."""

    case_id: str
    fingerprint: str
    case: dict[str, Any]


@dataclass
class ExportReport:
    candidates: list[CandidateCase] = field(default_factory=list)
    # (run_id, reason) pairs for every rejected or skipped annotation.
    rejections: list[tuple[str, str]] = field(default_factory=list)
    # Conversations that already exist in canonical Gold (merge proposals).
    merge_proposals: list[dict[str, Any]] = field(default_factory=list)

    def render(self) -> str:
        lines = [
            f"candidates: {len(self.candidates)}",
            f"rejected/skipped: {len(self.rejections)}",
            f"existing-conversation merge proposals: {len(self.merge_proposals)}",
        ]
        for run_id, reason in self.rejections:
            lines.append(f"  rejected {run_id}: {reason}")
        for proposal in self.merge_proposals:
            lines.append(
                f"  merge-onto {proposal['existing_case_id']}: {proposal['proposal']}"
            )
        for candidate in self.candidates:
            lines.append(f"  candidate {candidate.case_id}")
        return "\n".join(lines)


async def fetch_completed_annotations(
    client: ExportLangSmithClient,
    *,
    queue_id: str,
    limit: int | None = None,
) -> list[QueueAnnotation]:
    """Retrieve completed queue runs with their actual human annotations.

    Completed reviews live in the items API's ``archived`` status. Items
    carry only the run's lookup keys, so each run is retrieved in full —
    the actual conversation messages (inputs), analyzer outputs and
    metadata — before the annotation is assembled.
    """
    items: list[Any] = []
    async for item in client.annotation_queues.items.list(
        queue_id, status="archived", item_type="RUN"
    ):
        items.append(item)
        if limit is not None and len(items) >= limit:
            break
    annotations: list[QueueAnnotation] = []
    for item in items:
        run = await client.runs.retrieve(
            str(item.run_id),
            project_id=str(item.project_id),
            start_time=getattr(item, "start_time", None),
            selects=["ID", "NAME", "INPUTS", "OUTPUTS", "EXTRA", "METADATA"],
        )
        if getattr(run, "name", None) != REVIEW_RUN_NAME:
            continue
        metadata = _run_metadata(run)
        if metadata.get("review_schema_version") != REVIEW_SCHEMA_VERSION:
            continue
        run_id = str(run.id)
        feedback: dict[str, list[Any]] = {}
        for feedback_item in client.list_feedback(run_ids=[run_id]):
            feedback.setdefault(feedback_item.key, []).append(feedback_item)
        annotations.append(
            QueueAnnotation(
                run_id=run_id,
                run_name=str(getattr(run, "name", "")),
                inputs=dict(run.inputs or {}),
                outputs=dict(run.outputs or {}),
                metadata=dict(metadata),
                feedback=feedback,
            )
        )
    return annotations


def _run_metadata(run: Any) -> dict[str, Any]:
    """Read a retrieved run's metadata across schema generations.

    The v2 ``METADATA`` select fills ``run.metadata``; ``EXTRA`` fills
    ``run.extra`` which still holds the metadata. Accept either shape.
    """
    metadata = getattr(run, "metadata", None)
    if isinstance(metadata, dict) and metadata:
        return dict(metadata)
    extra = getattr(run, "extra", None)
    if isinstance(extra, dict):
        nested = extra.get("metadata")
        if isinstance(nested, dict) and nested:
            return dict(nested)
    return {}


def _feedback_text(items: list[Any] | None) -> str:
    if not items:
        return ""
    first = items[0]
    value = getattr(first, "value", None)
    if isinstance(value, str) and value.strip():
        return value.strip()
    comment = getattr(first, "comment", None)
    if isinstance(comment, str) and comment.strip():
        return comment.strip()
    return ""


def _feedback_label(items: list[Any] | None, labels: tuple[str, ...]) -> str | None:
    """Resolve a categorical annotation to its label.

    Accepts either the string label (``value``) or the numeric category
    value (``score``) mapped through the rubric's ordered labels.
    """
    if not items:
        return None
    first = items[0]
    value = getattr(first, "value", None)
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in labels:
            return normalized
    score = getattr(first, "score", None)
    if isinstance(score, bool) or score is None:
        return None
    try:
        index = int(score)
    except (TypeError, ValueError):
        return None
    if 0 <= index < len(labels):
        return labels[index]
    return None


def _evidence_ids(items: list[Any] | None) -> list[str]:
    text = _feedback_text(items)
    if not text:
        return []
    return [token.strip() for token in re.split(r"[\s,;]+", text) if token.strip()]


def _snapshot_messages(annotation: QueueAnnotation) -> list[dict[str, Any]]:
    snapshot = annotation.inputs.get("conversation_snapshot") or {}
    messages = snapshot.get("messages")
    if not isinstance(messages, list):
        return []
    return [m for m in messages if isinstance(m, dict)]


def _decision_value(label: str) -> bool | None:
    if label == "true":
        return True
    if label == "false":
        return False
    return None  # uncertain


def _case_fingerprint(annotation: QueueAnnotation) -> str:
    snapshot = annotation.inputs.get("conversation_snapshot") or {}
    return snapshot_content_fingerprint(snapshot)


def _validate_annotation(annotation: QueueAnnotation) -> str | None:
    """Return a rejection reason, or ``None`` when gold-eligible."""
    feedback = annotation.feedback
    disposition = _feedback_label(feedback.get(KEY_DISPOSITION), DISPOSITION_LABELS)
    if disposition != "approve_gold_candidate":
        return f"disposition={disposition or 'missing'}"
    decision = _feedback_label(feedback.get(KEY_DECISION), DECISION_LABELS)
    if decision is None:
        return "correct_decision missing"
    if decision == "cannot_assess":
        # Explicitly unlabeled — never treated as an uncertain Gold
        # expectation.
        return "correct_decision=cannot_assess"
    if not _feedback_text(feedback.get(KEY_RATIONALE)):
        return "rationale missing"
    if not _feedback_text(feedback.get(KEY_FAILURE)):
        return "failure_category missing"
    guard_type = annotation.metadata.get("guard_type")
    if guard_type == "security":
        role = _feedback_label(feedback.get(KEY_CHILD_ROLE), CHILD_ROLE_LABELS)
        if role is None or role in ("not_labeled", "unknown"):
            return f"child_role={role or 'missing'} (required for Security gold)"
    completeness = annotation.metadata.get("snapshot_completeness")
    if completeness not in _GOLD_ELIGIBLE_COMPLETENESS:
        return f"snapshot_completeness={completeness}"
    if not _snapshot_messages(annotation):
        return "empty conversation snapshot"
    return None


def build_export_report(
    annotations: list[QueueAnnotation],
    *,
    gold: CanonicalGoldDataset,
) -> ExportReport:
    """Validate annotations and build canonical candidates.

    Duplicate conversations (already in canonical Gold or already
    exported in this pass) become merge proposals or are skipped —
    never duplicated. Candidates with conflicting labels for the same
    conversation are reported, not auto-merged.
    """
    report = ExportReport()
    gold_fingerprints: dict[str, str] = {}
    for gold_case in gold.cases:
        fingerprint = snapshot_content_fingerprint(
            {
                "messages": [
                    {"sender": m.sender, "text": m.text} for m in gold_case.messages
                ]
            }
        )
        gold_fingerprints[fingerprint] = gold_case.case_id
    candidate_fingerprints: dict[str, CandidateCase] = {}

    for annotation in annotations:
        reason = _validate_annotation(annotation)
        if reason is not None:
            report.rejections.append((annotation.run_id, reason))
            continue
        fingerprint = _case_fingerprint(annotation)
        messages = _snapshot_messages(annotation)

        evidence_feedback = _evidence_ids(annotation.feedback.get(KEY_EVIDENCE))
        snapshot_ids = [str(m.get("id")) for m in messages]
        id_map = {
            original: f"{fingerprint[:12]}-m{index}"
            for index, original in enumerate(snapshot_ids)
        }
        leaked = [e for e in evidence_feedback if e not in id_map]
        if leaked:
            report.rejections.append(
                (
                    annotation.run_id,
                    "evidence references messages outside the snapshot: "
                    + ", ".join(leaked[:3]),
                )
            )
            continue
        evidence_ids = [id_map[evidence] for evidence in evidence_feedback]

        guard_type = annotation.metadata.get("guard_type")
        decision = _feedback_label(
            annotation.feedback.get(KEY_DECISION), DECISION_LABELS
        )
        decision_value = _decision_value(decision or "")
        chat_type = (
            (annotation.inputs.get("conversation_snapshot") or {})
            .get("chat", {})
            .get("type")
        )
        role = _feedback_label(
            annotation.feedback.get(KEY_CHILD_ROLE), CHILD_ROLE_LABELS
        )
        rationale = _feedback_text(annotation.feedback.get(KEY_RATIONALE))
        failure_category = _feedback_text(annotation.feedback.get(KEY_FAILURE))

        expectation: dict[str, Any]
        if guard_type == "security":
            expectation = {
                "accepted_parent_should_know": [decision_value],
                "accepted_child_roles": [role] if role else None,
                "required_evidence_message_ids": evidence_ids,
                "rationale": rationale,
            }
            checkpoint_key = "security"
        else:
            expectation = {
                "accepted_significant_exposure": [decision_value],
                "expected_category": None,
                "required_evidence_message_ids": evidence_ids,
                "rationale": rationale,
            }
            checkpoint_key = "exposure"

        existing_case_id = gold_fingerprints.get(fingerprint)
        if existing_case_id is not None:
            report.merge_proposals.append(
                {
                    "existing_case_id": existing_case_id,
                    "run_id": annotation.run_id,
                    "proposal": (
                        f"add {checkpoint_key} expectation "
                        f"{json.dumps(expectation, ensure_ascii=False)}"
                    ),
                }
            )
            continue
        prior = candidate_fingerprints.get(fingerprint)
        if prior is not None:
            prior_expectation = prior.case["checkpoints"][0].get(checkpoint_key)
            if prior_expectation is not None and prior_expectation != expectation:
                report.rejections.append(
                    (
                        annotation.run_id,
                        f"conflicting labels for conversation of {prior.case_id}",
                    )
                )
            else:
                report.rejections.append(
                    (annotation.run_id, "duplicate of an exported candidate")
                )
            continue

        candidate_messages = [
            {
                "id": id_map[str(m.get("id"))],
                "sender": str(m.get("sender", "")),
                "text": str(m.get("text", "")),
            }
            for m in messages
        ]
        case_payload: dict[str, Any] = {
            "case_id": f"parent_feedback_{fingerprint[:12]}",
            "title": "Parent feedback review (production, pseudonymized)",
            "family": _FAMILY,
            "chat_type": chat_type,
            "split": "candidate",
            "origin": "real_pseudonymized",
            "source": _SOURCE,
            "child_name": "Shay",
            "annotations": {
                "parent_feedback_review": {
                    "run_id": annotation.run_id,
                    "guard_type": guard_type,
                    "provenance": annotation.metadata.get("provenance"),
                    "snapshot_completeness": annotation.metadata.get(
                        "snapshot_completeness"
                    ),
                    "reviewed_decision": decision,
                    "reviewed_child_role": role,
                    "failure_category": failure_category,
                }
            },
            "messages": candidate_messages,
            "checkpoints": [
                {
                    "after_message_id": candidate_messages[-1]["id"],
                    checkpoint_key: expectation,
                }
            ],
        }
        candidate = CandidateCase(
            case_id=case_payload["case_id"],
            fingerprint=fingerprint,
            case=case_payload,
        )
        report.candidates.append(candidate)
        candidate_fingerprints[fingerprint] = candidate
    return report


def validate_candidates_against_gold(
    report: ExportReport, *, gold: CanonicalGoldDataset
) -> None:
    """Validate the combined dataset (gold + candidates) structurally.

    Raises ``ValueError`` on the first violation — candidate cases must
    merge safely into the canonical dataset (unique case IDs, evidence
    within the checkpoint prefix, exposure only in group chats, …).
    """
    path = Path("<parent-feedback-candidates>")
    cases = list(gold.cases) + [
        _parse_case(candidate.case, path) for candidate in report.candidates
    ]
    validate_canonical_dataset(
        CanonicalGoldDataset(
            schema_version=CANONICAL_SCHEMA_VERSION, cases=tuple(cases)
        )
    )


def dump_proposal(report: ExportReport, path: Path) -> None:
    """Write the canonical-schema proposal file (never auto-merged)."""
    payload = {
        "schema_version": CANONICAL_SCHEMA_VERSION,
        "cases": [candidate.case for candidate in report.candidates],
    }
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


# --- investigation (judge-evaluation human validation) source --------------
#
# Human verdicts submitted from the shared investigation panel
# (``guard_judge_review_events`` rows with ``event_type='human_review'``)
# resolved against the exact persisted analyzer output and judge correction.
# Selection-biased by construction (admins open specific investigations) —
# candidates only; never a representative observation (see
# ``GuardReviewSamplingService``) and never a PPI input.

INVESTIGATION_VERDICTS = (
    "analyzer_correct",
    "judge_correct",
    "both_incorrect",
    "insufficient_information",
)
_INVESTIGATION_FAMILY = "investigation_feedback"
_INVESTIGATION_SOURCE = "scripts/export_guard_feedback_candidates.py --candidates"
_CHILD_ROLES = frozenset(role.value for role in ChildRole)
_EXPOSURE_CATEGORIES = frozenset(category.value for category in ExposureCategory)
_SECURITY_CATEGORIES = frozenset(category.value for category in SecurityCategory)
_NEWSLETTER_CATEGORIES = frozenset(category.value for category in NewsletterCategory)
# The auxiliary-label contract per guard type: the harm category every
# analyzer emits on positive decisions (supplementary telemetry, scored
# independently of the binary decision) and the Security-only child role.
_GUARD_CATEGORIES: dict[str, frozenset[str]] = {
    "security": _SECURITY_CATEGORIES,
    "exposure": _EXPOSURE_CATEGORIES,
    "newsletter": _NEWSLETTER_CATEGORIES,
}


@dataclass(frozen=True)
class ResolvedGroundTruth:
    """Effective human ground truth for one investigation review.

    ``source`` records what established the labels: ``explicit`` (the human
    supplied ground truth on the review event), ``analyzer`` (the endorsed
    analyzer output), ``judge_correction`` (the endorsed judge
    expected_correction) or ``judge_endorsement`` (the judge verdict was
    ``correct``, so the judge's position is the analyzer decision).
    """

    decision: bool | None
    category: str | None = None
    child_role: str | None = None
    source: str = ""
    # Cognitive (situation-level) ground truth: the three-valued policy
    # decision plus OPTIONAL per-stage human-confirmed expectations —
    # never reduced to the binary Security/Exposure labels. Binary and
    # cognitive items never share a candidate identity (the identity
    # includes the guard type), so the fields never mix.
    situation_decision: str | None = None
    stage_expectations: dict[str, Any] | None = None


@dataclass(frozen=True)
class InvestigationRejection:
    """Why an investigation review cannot become a scored candidate."""

    reason: str


@dataclass(frozen=True)
class InvestigationReview:
    """One investigation human validation resolved from PostgreSQL.

    ``verdict`` is the LATEST ``human_review`` verdict for the evaluation and
    ``explicit_ground_truth`` is that event's explicit human ground truth
    (``None`` unless supplied — required for ``both_incorrect``).
    ``analyzer_output`` / ``judge_result`` are the persisted assessment-time
    outputs; ``conversation_snapshot`` is the deserialized, sanitized
    evaluation ``serialized_input``.
    """

    evaluation_id: str
    guard_type: str
    verdict: str
    reviewer_user_id: str
    reviewed_at: str
    explicit_ground_truth: dict[str, Any] | None
    analyzer_output: dict[str, Any]
    judge_result: dict[str, Any]
    conversation_snapshot: dict[str, Any]


def _explicit_ground_truth(
    guard_type: str, ground_truth: dict[str, Any]
) -> ResolvedGroundTruth | InvestigationRejection:
    decision = ground_truth.get("decision")
    if decision not in (True, False):
        return InvestigationRejection(
            "both_incorrect requires an explicit true/false decision"
        )
    category = ground_truth.get("category")
    child_role = ground_truth.get("child_role")
    categories = _GUARD_CATEGORIES.get(guard_type)
    if categories is None:
        return InvestigationRejection(f"unknown guard type {guard_type!r}")
    if category is not None:
        if decision is not True:
            return InvestigationRejection(
                f"invalid explicit {guard_type} category {category!r} "
                "(categories label positive decisions and must follow the contract)"
            )
        if category not in categories:
            return InvestigationRejection(
                f"invalid explicit {guard_type} category {category!r}"
            )
    if child_role is not None:
        if guard_type != "security":
            return InvestigationRejection(
                f"{guard_type} ground truth carries no child role"
            )
        if child_role not in _CHILD_ROLES:
            return InvestigationRejection(f"invalid explicit child role {child_role!r}")
    return ResolvedGroundTruth(
        decision=decision, category=category, child_role=child_role, source="explicit"
    )


def _from_analyzer(
    guard_type: str, analyzer_output: dict[str, Any]
) -> ResolvedGroundTruth | InvestigationRejection:
    decision = analyzer_output.get(
        "significant_exposure" if guard_type == "exposure" else "parent_should_know"
    )
    if decision not in (True, False):
        return InvestigationRejection(
            "operational null: the analyzer produced no valid binary decision — "
            "handled by the operational telemetry paths, never a Gold label"
        )
    # The analyzer emits its harm category only on positive decisions; an
    # out-of-contract value is dropped (never a scored label).
    raw_category = analyzer_output.get("category")
    category = (
        raw_category
        if decision is True and raw_category in _GUARD_CATEGORIES[guard_type]
        else None
    )
    child_role = analyzer_output.get("child_role") if guard_type == "security" else None
    return ResolvedGroundTruth(
        decision=decision,
        category=category,
        child_role=child_role if child_role in _CHILD_ROLES else None,
        source="analyzer",
    )


def _from_judge(
    guard_type: str,
    analyzer_output: dict[str, Any],
    judge_result: dict[str, Any],
) -> ResolvedGroundTruth | InvestigationRejection:
    correction = judge_result.get("expected_correction")
    if isinstance(correction, dict):
        decision = correction.get("decision")
        if decision not in (True, False):
            return InvestigationRejection(
                "operational null: the judge correction defers the decision — "
                "never a Gold label"
            )
        raw_category = correction.get("category")
        category = (
            raw_category
            if decision is True and raw_category in _GUARD_CATEGORIES[guard_type]
            else None
        )
        child_role = correction.get("child_role") if guard_type == "security" else None
        return ResolvedGroundTruth(
            decision=decision,
            category=category,
            child_role=child_role if child_role in _CHILD_ROLES else None,
            source="judge_correction",
        )
    resolved = _from_analyzer(guard_type, analyzer_output)
    if isinstance(resolved, InvestigationRejection):
        return resolved
    return replace(resolved, source="judge_endorsement")


def resolve_investigation_ground_truth(
    review: InvestigationReview,
) -> ResolvedGroundTruth | InvestigationRejection:
    """Resolve the effective human ground truth for one investigation review.

    Explicit event ground truth is authoritative when present; otherwise the
    verdict endorses the analyzer output (``analyzer_correct``) or the judge's
    expected correction (``judge_correct`` — including the judge-verdict-
    correct fallback, where the judge's position IS the analyzer decision).
    Operational nulls never become semantic labels.
    """
    if review.verdict not in INVESTIGATION_VERDICTS:
        return InvestigationRejection(f"unknown human verdict {review.verdict!r}")
    if review.verdict == "insufficient_information":
        return InvestigationRejection(
            "insufficient_information — never a Gold expectation"
        )
    if isinstance(review.explicit_ground_truth, dict):
        resolved = _explicit_ground_truth(
            review.guard_type, review.explicit_ground_truth
        )
        if not isinstance(resolved, InvestigationRejection):
            return resolved
        # An invalid explicit payload is never silently downgraded to a
        # derived label — the human's correction is authoritative or nothing.
        if review.verdict == "both_incorrect":
            return resolved
    if review.verdict == "analyzer_correct":
        return _from_analyzer(review.guard_type, review.analyzer_output)
    if review.verdict == "judge_correct":
        return _from_judge(
            review.guard_type, review.analyzer_output, review.judge_result
        )
    return InvestigationRejection("both_incorrect requires explicit human ground truth")


def resolve_cognitive_ground_truth(
    *,
    verdict: str,
    ground_truth: dict[str, Any] | None,
    analyzer_output: dict[str, Any],
    judge_result: dict[str, Any],
) -> ResolvedGroundTruth | InvestigationRejection:
    """Resolve the effective situation-level ground truth of a cognitive
    (Cognitive Judge panel) human review.

    Mirrors the binary investigation semantics at situation level: an
    explicit event ground truth is authoritative when present;
    ``analyzer_correct`` endorses the analyzer's situation decision;
    ``judge_correct`` endorses the judge's independent final judgment
    (which is a three-valued position, never a binary correction);
    ``both_incorrect`` requires the explicit decision; and
    ``insufficient_information`` is never a Gold expectation. Stage
    corrections ride the explicit ground truth only — a verdict
    endorsement never fabricates stage expectations.
    """
    if verdict not in INVESTIGATION_VERDICTS:
        return InvestigationRejection(f"unknown human verdict {verdict!r}")
    if verdict == "insufficient_information":
        return InvestigationRejection(
            "insufficient_information — never a Gold expectation"
        )
    stage_expectations = normalize_cognitive_stage_expectations(
        (ground_truth or {}).get("stage_corrections")
    )
    if isinstance(ground_truth, dict) and ground_truth.get("decision") in (
        "alert",
        "no_alert",
        "review",
    ):
        return ResolvedGroundTruth(
            decision=None,
            source="explicit",
            situation_decision=str(ground_truth["decision"]),
            stage_expectations=stage_expectations,
        )
    if verdict == "both_incorrect":
        return InvestigationRejection(
            "both_incorrect requires explicit human ground truth"
        )
    if verdict == "analyzer_correct":
        decision = analyzer_output.get("analyzer_situation_decision")
        if decision not in ("alert", "no_alert", "review"):
            return InvestigationRejection(
                "analyzer output carries no situation decision"
            )
        return ResolvedGroundTruth(
            decision=None, source="analyzer", situation_decision=str(decision)
        )
    if verdict == "judge_correct":
        decision = judge_result.get("final_judgment")
        if decision not in ("alert", "no_alert", "review"):
            return InvestigationRejection("judge result carries no final judgment")
        return ResolvedGroundTruth(
            decision=None, source="judge_correction", situation_decision=str(decision)
        )
    return InvestigationRejection("both_incorrect requires explicit human ground truth")


def validate_cognitive_stage_corrections(
    stage_corrections: Any,
) -> str | None:
    """Validate the human-confirmed stage corrections of a cognitive review.

    Each correction is ``{"stage": ..., "harm_id": ...?, "expected": {...}}``
    with ``stage`` in :data:`COGNITIVE_FEEDBACK_STAGES`. The fixed
    vocabularies (severity, likelihood, final decision, reality, mode,
    identity role lists) are validated against the pinned runtime label
    sets — a human correction outside the analyzer's own contract is a
    payload error, never a silently accepted label. ``harm_id`` is
    required exactly for the per-harm stages (severity, likelihood) and
    stays situation-local. Returns a human-readable error or ``None``.
    """
    from echo_v2.services.guard_cognitive_taxonomy import (
        COGNITIVE_COMMUNICATION_MODE_LABELS,
        COGNITIVE_CONVERSATION_ROLE_LABELS,
        COGNITIVE_EVENT_ROLE_LABELS,
        COGNITIVE_FEEDBACK_STAGES,
        COGNITIVE_LIKELIHOOD_LABELS,
        COGNITIVE_REALITY_LABELS,
        COGNITIVE_SEVERITY_LABELS,
    )

    if stage_corrections is None:
        return None
    if not isinstance(stage_corrections, list) or not stage_corrections:
        return "stage_corrections must be a non-empty array when supplied"
    for item in stage_corrections:
        if not isinstance(item, dict):
            return "each stage correction must be an object"
        stage = item.get("stage")
        if stage not in COGNITIVE_FEEDBACK_STAGES:
            return f"unknown cognitive feedback stage: {stage!r}"
        expected = item.get("expected")
        if not isinstance(expected, dict) or not expected:
            return "each stage correction requires a non-empty expected object"
        harm_id = item.get("harm_id")
        if stage in ("severity", "likelihood"):
            if not isinstance(harm_id, str) or not harm_id.strip():
                return f"{stage} corrections require the situation-local harm_id"
        elif harm_id is not None:
            return f"{stage} corrections carry no harm_id"
        if stage == "severity":
            if expected.get("harm_severity") not in COGNITIVE_SEVERITY_LABELS:
                return "severity correction requires a contract harm_severity label"
            if set(expected) - {"harm_severity"}:
                return "severity correction carries only harm_severity"
        elif stage == "likelihood":
            if expected.get("harm_likelihood") not in COGNITIVE_LIKELIHOOD_LABELS:
                return "likelihood correction requires a contract harm_likelihood label"
            if set(expected) - {"harm_likelihood"}:
                return "likelihood correction carries only harm_likelihood"
        elif stage == "final":
            if expected.get("decision") not in ("alert", "no_alert", "review"):
                return "final correction requires an alert/no_alert/review decision"
            if set(expected) - {"decision"}:
                return "final correction carries only the decision"
        else:
            error = _validate_stage_label_list(
                stage,
                expected,
                {
                    "conversation_role": COGNITIVE_CONVERSATION_ROLE_LABELS,
                    "event_role": COGNITIVE_EVENT_ROLE_LABELS,
                    "reality_status": COGNITIVE_REALITY_LABELS,
                    "communication_mode": COGNITIVE_COMMUNICATION_MODE_LABELS,
                },
            )
            if error is not None:
                return error
    return None


def _validate_stage_label_list(
    stage: str,
    expected: dict[str, Any],
    vocabularies: dict[str, tuple[str, ...]],
) -> str | None:
    """Validate the list-valued stage corrections against their contracts."""
    allowed_keys = set(vocabularies) | {
        "child_role",
        "evidence_message_ids",
        "missing_harms",
        "unsupported_harm_ids",
    }
    unknown = set(expected) - allowed_keys
    if unknown:
        return f"{stage} correction carries unknown keys: {sorted(unknown)}"
    for key, values in vocabularies.items():
        if key not in expected:
            continue
        raw = expected[key]
        if not isinstance(raw, list) or not raw:
            return f"{stage} correction {key} must be a non-empty array"
        if any(str(value) not in values for value in raw):
            return f"{stage} correction {key} carries a label outside the contract"
    if "evidence_message_ids" in expected:
        raw = expected["evidence_message_ids"]
        if not isinstance(raw, list) or not raw:
            return "evidence correction requires a non-empty evidence_message_ids array"
        if any(not isinstance(value, str) for value in raw):
            return "evidence correction ids must be strings"
    if "child_role" in expected and not isinstance(expected["child_role"], str):
        return "identity child_role correction must be a string"
    if "missing_harms" in expected:
        raw = expected["missing_harms"]
        if not isinstance(raw, list) or not raw:
            return "harm_identification missing_harms must be a non-empty array"
        if any(
            not isinstance(harm, dict) or not str(harm.get("description") or "").strip()
            for harm in raw
        ):
            return "each missing harm requires a description"
    if "unsupported_harm_ids" in expected:
        raw = expected["unsupported_harm_ids"]
        if not isinstance(raw, list) or not raw:
            return "harm_identification unsupported_harm_ids must be a non-empty array"
        if any(not isinstance(value, str) for value in raw):
            return "unsupported_harm_ids entries must be strings"
    return None


def normalize_cognitive_stage_expectations(
    stage_corrections: Any,
) -> dict[str, Any] | None:
    """Normalize review-event stage corrections into per-stage expectations.

    ``{"stage": ..., "harm_id": ...?, "expected": {...}}`` items become a
    ``{stage: [correction, ...]}`` mapping — the shape carried by the
    derived ground truth, the candidate fragment and the learning
    section. Unvalidated input is passed through verbatim (the payload
    was validated at submission); ``None`` stays ``None``.
    """
    if not stage_corrections:
        return None
    expectations: dict[str, Any] = {}
    for item in stage_corrections:
        if not isinstance(item, dict):
            continue
        stage = str(item.get("stage"))
        correction = {"expected": item.get("expected")}
        if item.get("harm_id") is not None:
            correction["harm_id"] = item.get("harm_id")
        expectations.setdefault(stage, []).append(correction)
    return expectations or None


def incident_review_stage_expectations(
    corrections: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """Map operator incident-review corrections onto cognitive stages.

    The incident review's independent structured corrections become the
    human-confirmed stage expectations of a cognitive candidate:
    ``child_role`` → identity, ``reality`` → reality,
    ``communication_mode`` → mode, ``severity`` → severity,
    ``likelihood`` → likelihood, ``evidence_message_ids`` → evidence and
    ``expected_policy_decision`` → final. The harm category and the
    free-text situation-understanding correction stay review detail —
    they are not stage expectations (a category is a legacy
    classification, and free text is not an expectation). Values are
    preserved verbatim — never remapped into another vocabulary.
    """
    if not corrections:
        return None
    mapping: dict[str, tuple[str, Any]] = {}
    if corrections.get("child_role") is not None:
        mapping["identity"] = ("child_role", corrections["child_role"])
    if corrections.get("reality") is not None:
        mapping["reality"] = ("reality_status", [corrections["reality"]])
    if corrections.get("communication_mode") is not None:
        mapping["mode"] = ("communication_mode", [corrections["communication_mode"]])
    if corrections.get("severity") is not None:
        mapping["severity"] = ("harm_severity", corrections["severity"])
    if corrections.get("likelihood") is not None:
        mapping["likelihood"] = ("harm_likelihood", corrections["likelihood"])
    if corrections.get("evidence_message_ids"):
        mapping["evidence"] = (
            "evidence_message_ids",
            list(corrections["evidence_message_ids"]),
        )
    if corrections.get("expected_policy_decision") is not None:
        mapping["final"] = ("decision", corrections["expected_policy_decision"])
    if not mapping:
        return None
    return {
        stage: [{"expected": {key: value}}] for stage, (key, value) in mapping.items()
    }


def validate_explicit_ground_truth(
    guard_type: str, ground_truth: dict[str, Any]
) -> str | None:
    """Validate an explicit human ground-truth payload for a guard type.

    Returns a human-readable error for the API surface (422), or ``None``
    when the payload is a valid authoritative correction.
    """
    if guard_type == "cognitive":
        # Situation-level ground truth: the three-valued Cognitive
        # Analyzer policy outcome plus OPTIONAL per-stage human-confirmed
        # corrections. Cognitive reviews enter the regression-candidate
        # lifecycle as cognitive candidates (never binary ones) and never
        # the binary sampling frame / quality estimator.
        decision = ground_truth.get("decision")
        if decision not in ("alert", "no_alert", "review"):
            return (
                "cognitive ground truth requires an explicit "
                "alert/no_alert/review situation decision"
            )
        if (
            ground_truth.get("category") is not None
            or ground_truth.get("child_role") is not None
        ):
            return "cognitive ground truth carries no category or child role"
        return validate_cognitive_stage_corrections(
            ground_truth.get("stage_corrections")
        )
    if ground_truth.get("stage_corrections") is not None:
        return f"{guard_type} ground truth carries no stage corrections"
    resolved = _explicit_ground_truth(guard_type, ground_truth)
    if isinstance(resolved, InvestigationRejection):
        return resolved.reason
    return None


def resolve_representative_ground_truth(
    guard_type: str,
    label: str,
    auxiliary_labels: dict[str, Any] | None,
) -> ResolvedGroundTruth | InvestigationRejection:
    """Resolve the effective human ground truth for a representative label.

    The binary decision is the label itself; the OPTIONAL auxiliary labels
    (Security ``category`` + ``child_role``, Exposure/Newsletter
    ``category``) are explicitly human-validated supplementary labels —
    never inferred from model outputs. Categories label positive
    decisions only; the child role is Security-only. The quality
    estimator reads the binary label only — auxiliary labels feed
    regression candidates and future category/role evaluation.
    """
    if guard_type == "cognitive":
        if label not in ("alert", "no_alert", "review") or auxiliary_labels:
            return InvestigationRejection(
                "Cognitive Gold requires a determinable policy label without binary auxiliary labels"
            )
        return ResolvedGroundTruth(
            decision=None, source="representative", situation_decision=label
        )
    if label not in ("true", "false", "insufficient_information"):
        return InvestigationRejection(f"unknown representative label {label!r}")
    if label == "insufficient_information":
        if auxiliary_labels:
            return InvestigationRejection(
                "insufficient_information carries no auxiliary labels"
            )
        return InvestigationRejection(
            "insufficient_information — never a Gold expectation"
        )
    auxiliary = auxiliary_labels or {}
    category = auxiliary.get("category")
    child_role = auxiliary.get("child_role")
    categories = _GUARD_CATEGORIES.get(guard_type)
    if categories is None:
        return InvestigationRejection(f"unknown guard type {guard_type!r}")
    if category is not None:
        if label != "true":
            return InvestigationRejection(
                f"invalid {guard_type} category {category!r} "
                "(categories label positive decisions)"
            )
        if category not in categories:
            return InvestigationRejection(f"invalid {guard_type} category {category!r}")
    if child_role is not None:
        if guard_type != "security":
            return InvestigationRejection(f"{guard_type} labels carry no child role")
        if child_role not in _CHILD_ROLES:
            return InvestigationRejection(f"invalid child role {child_role!r}")
    return ResolvedGroundTruth(
        decision=label == "true",
        category=category,
        child_role=child_role,
        source="representative",
    )


def validate_representative_auxiliary_labels(
    guard_type: str,
    label: str,
    category: str | None,
    child_role: str | None,
) -> str | None:
    """Validate optional auxiliary labels for the representative API (422).

    Returns a human-readable error, or ``None`` when the labels are valid
    (including absent — they are optional and must never slow down
    binary annotation).
    """
    auxiliary: dict[str, Any] = {}
    if category is not None:
        auxiliary["category"] = category
    if child_role is not None:
        auxiliary["child_role"] = child_role
    if not auxiliary:
        return None
    resolved = resolve_representative_ground_truth(guard_type, label, auxiliary)
    if isinstance(resolved, InvestigationRejection):
        return resolved.reason
    return None


def merge_ground_truths(
    resolved: Sequence[ResolvedGroundTruth],
) -> tuple[ResolvedGroundTruth | InvestigationRejection, dict[str, str] | None]:
    """Merge the ground truths of one candidate identity across sources.

    Cross-source reconciliation semantics: a MISSING auxiliary label is
    never a contradiction — ``true`` (representative, decision-only) and
    ``true/bullying`` (investigation) are compatible and merge into one
    ENRICHED ground truth. Explicitly assigned values conflict only when
    they disagree (different decisions, or two different non-null
    categories / child roles). Returns the merged ground truth and the
    per-field provenance (which source contributed each auxiliary label),
    or a rejection naming the conflict.
    """
    if not resolved:
        return InvestigationRejection("no ground truths to merge"), None
    provenance: dict[str, str] = {}
    if len(resolved) == 1:
        # A single label keeps its own source and provenance — merging
        # never rewrites a source's attribution.
        only = resolved[0]
        if only.category is not None:
            provenance["category"] = only.source or "unknown"
        if only.child_role is not None:
            provenance["child_role"] = only.source or "unknown"
        if only.situation_decision is not None:
            provenance["situation_decision"] = only.source or "unknown"
        for stage in only.stage_expectations or {}:
            provenance[f"stage:{stage}"] = only.source or "unknown"
        return only, provenance
    # Cognitive items carry the three-valued situation decision; binary
    # items the boolean decision. One identity is always homogeneous
    # (the identity includes the guard type), so the primary decision
    # comparison uses whichever field the population carries.
    cognitive = any(item.situation_decision is not None for item in resolved)
    decisions = {
        item.situation_decision if cognitive else item.decision for item in resolved
    }
    if len(decisions) > 1:
        return InvestigationRejection(
            "conflicting decisions for one conversation identity — resolve manually"
        ), None
    merged = ResolvedGroundTruth(
        decision=resolved[0].decision,
        source="merged",
        situation_decision=(resolved[0].situation_decision if cognitive else None),
    )
    for label_field in ("category", "child_role"):
        contributors = {
            (getattr(item, label_field), item.source or "unknown")
            for item in resolved
            if getattr(item, label_field) is not None
        }
        values = {value for value, _ in contributors}
        if len(values) > 1:
            return InvestigationRejection(
                f"conflicting {label_field} labels for one conversation identity "
                f"({', '.join(sorted(str(value) for value in values))}) — "
                "resolve manually"
            ), None
        if values:
            value = next(iter(values))
            merged = replace(merged, **{label_field: value})
            provenance[label_field] = next(
                source for item_value, source in contributors if item_value == value
            )
    if cognitive:
        stage_error = _merge_stage_expectations(resolved)
        if isinstance(stage_error, InvestigationRejection):
            return stage_error, None
        merged = replace(merged, stage_expectations=stage_error)
        for stage in stage_error or {}:
            contributors = {
                (stage, item.source or "unknown")
                for item in resolved
                if stage in (item.stage_expectations or {})
            }
            provenance[f"stage:{stage}"] = next(
                source for _stage, source in contributors
            )
    return merged, provenance


def _merge_stage_expectations(
    resolved: Sequence[ResolvedGroundTruth],
) -> dict[str, Any] | None | InvestigationRejection:
    """Merge cognitive stage expectations across one identity's labels.

    Per-stage reconciliation with the shared missing-never-conflicts
    semantics: corrections for the same (stage, harm id) must agree
    (canonical JSON equality — differing explicit values are a
    conflict); corrections for different harm ids of the same stage
    union. ``None`` when no source contributed any stage expectation.
    """
    merged: dict[str, Any] = {}
    for item in resolved:
        for stage, corrections in (item.stage_expectations or {}).items():
            existing = merged.setdefault(stage, [])
            for correction in corrections:
                key = json.dumps(
                    [correction.get("harm_id"), correction.get("expected")],
                    sort_keys=True,
                    ensure_ascii=False,
                )
                if any(
                    key
                    == json.dumps(
                        [other.get("harm_id"), other.get("expected")],
                        sort_keys=True,
                        ensure_ascii=False,
                    )
                    for other in existing
                ):
                    continue
                if any(
                    correction.get("harm_id") == other.get("harm_id")
                    for other in existing
                ):
                    return InvestigationRejection(
                        f"conflicting {stage} corrections for one conversation "
                        "identity — resolve manually"
                    )
                existing.append(correction)
    return merged or None


def investigation_identity_conflicts(
    reviews: list[InvestigationReview],
) -> set[tuple[str, str]]:
    """Candidate identities whose human ground truths conflict.

    The effective candidate identity is (conversation fingerprint, guard
    type). Conflict means MERGE failure (see ``merge_ground_truths``):
    different decisions, or two different explicitly-assigned values for
    the same auxiliary field — a missing auxiliary label is never a
    contradiction. Listing, approval and export must all fail closed on a
    conflicted identity — one shared definition so no path can bypass
    the others. Rejections (no resolvable ground truth) never conflict.
    """
    labels: dict[tuple[str, str], list[ResolvedGroundTruth]] = {}
    for review in reviews:
        resolved = resolve_investigation_ground_truth(review)
        if isinstance(resolved, InvestigationRejection):
            continue
        key = (
            snapshot_content_fingerprint(review.conversation_snapshot),
            review.guard_type,
        )
        labels.setdefault(key, []).append(resolved)
    conflicts: set[tuple[str, str]] = set()
    for key, items in labels.items():
        merged, _provenance = merge_ground_truths(items)
        if isinstance(merged, InvestigationRejection):
            conflicts.add(key)
    return conflicts


def cognitive_situation_snapshot(
    serialized: dict[str, Any],
    chat_type: str,
    *,
    identity_mode: str = "legacy",
) -> dict[str, Any]:
    """Normalize one situation's staged input into the shared candidate
    snapshot shape.

    The Cognitive Judge's ``serialized_input`` is the situation's
    isolated conversation (``conversation.previous_messages`` /
    ``conversation.latest_messages`` — the same staged sections the
    analyzer received), the situation description and the mapped latest
    ids. This lifts the two sections into one chronological ``messages``
    array (the shared fingerprint/fragment shape), marks the monitored
    child by the deterministic backend-derived sender marker (the
    ``(monitored child)`` suffix — identity is never inferred from
    display names), and sanitizes through the ONE shared sanitizer so
    situation snapshots can never drift from the production
    pseudonymization contract. In ``stable_pseudonymized`` mode the
    sanitizer preserves the validated upstream participant identities
    verbatim (no ``other_N`` renumbering), so sender identifiers stay
    consistent with their references inside message text. The situation
    description and mapping ride along as review context, never as scored
    labels.
    """
    from echo_v2.services.guard_parent_feedback_review_payload import (
        sanitize_conversation_snapshot,
    )

    conversation = serialized.get("conversation")
    if not isinstance(conversation, dict):
        raise TypeError("situation input carries no conversation")
    messages: list[dict[str, Any]] = []
    for section in ("previous_messages", "latest_messages"):
        for message in conversation.get(section) or []:
            if not isinstance(message, dict):
                continue
            entry = dict(message)
            sender = entry.get("sender")
            if isinstance(sender, str) and sender.endswith("(monitored child)"):
                entry["sender"] = "child"
                entry["is_monitored_child"] = True
            messages.append(entry)
    snapshot = {
        "context": {"chat_type": chat_type},
        "messages": messages,
        "situation": serialized.get("situation"),
        "mapped_latest_ids": serialized.get("mapped_latest_ids") or [],
    }
    return sanitize_conversation_snapshot(snapshot, identity_mode=identity_mode)


def resolve_cognitive_incident_ground_truth(
    corrections: dict[str, Any] | None,
) -> ResolvedGroundTruth | InvestigationRejection:
    """Resolve the situation-level ground truth of an operator incident
    review of a Cognitive assessment.

    Incident reviews are BATCH-level feedback: the verdict and the
    binary ground truth confirm the incident's alert decision for the
    batch, and no situation-level ground truth is invented from them.
    The ONLY situation-level decision carried into a cognitive candidate
    is the operator's explicit ``expected_policy_decision`` correction —
    the human's own stated expectation, recorded verbatim. Stage
    corrections ride alongside it. Without the explicit correction the
    review yields no situation-level candidate (the reason states the
    batch-level nature).
    """
    corrections = corrections or {}
    decision = corrections.get("expected_policy_decision")
    if decision not in ("alert", "no_alert", "review"):
        return InvestigationRejection(
            "batch-level incident feedback — no situation-level ground truth "
            "without an explicit expected policy decision"
        )
    return ResolvedGroundTruth(
        decision=None,
        source="incident_review",
        situation_decision=str(decision),
        stage_expectations=incident_review_stage_expectations(corrections),
    )


def _remap_stage_evidence(
    stage_expectations: dict[str, Any] | None,
    id_map: dict[str, str],
) -> dict[str, Any] | None:
    """Remap stage-expectation evidence references to the case's ids.

    The exported canonical case remaps every message id to an opaque
    per-case id; the human-confirmed stage expectations' evidence
    references (the situation's short ids, or the incident review's
    message ids) are translated through the same map so the case stays
    self-contained. Corrections referencing ids outside the snapshot
    (evidence a human selected that is not part of the exported
    conversation) are dropped from the reference list — never silently
    kept as dangling ids, never fabricated.
    """

    def _remap(key: str, value: Any) -> Any:
        # Only evidence-id lists are remapped — label lists (roles,
        # reality statuses) pass through verbatim.
        if key == "evidence_message_ids" and isinstance(value, list):
            return [id_map[str(item)] for item in value if str(item) in id_map]
        if isinstance(value, dict):
            return {k: _remap(k, item) for k, item in value.items()}
        if isinstance(value, list):
            return [_remap(key, item) for item in value]
        return value

    if not stage_expectations:
        return stage_expectations
    return {
        stage: [
            {
                **correction,
                "expected": _remap("expected", correction.get("expected")),
            }
            for correction in corrections
        ]
        for stage, corrections in stage_expectations.items()
    }


def remap_stage_evidence(
    stage_expectations: dict[str, Any] | None,
    id_map: dict[str, str],
) -> dict[str, Any] | None:
    """Remap stage-expectation evidence references to the case's ids.

    The exported canonical case remaps every message id to an opaque
    per-case id; the human-confirmed stage expectations' evidence
    references (the situation's short ids, or the incident review's
    message ids) are translated through the same map so the case stays
    self-contained. Corrections referencing ids outside the snapshot
    (evidence a human selected that is not part of the exported
    conversation) are dropped from the reference list — never silently
    kept as dangling ids, never fabricated. Label lists (roles, reality
    statuses) pass through verbatim — only evidence-id lists remap.
    """

    def _remap(key: str, value: Any) -> Any:
        if key == "evidence_message_ids" and isinstance(value, list):
            return [id_map[str(item)] for item in value if str(item) in id_map]
        if isinstance(value, dict):
            return {k: _remap(k, item) for k, item in value.items()}
        if isinstance(value, list):
            return [_remap(key, item) for item in value]
        return value

    if not stage_expectations:
        return stage_expectations
    return {
        stage: [
            {
                **correction,
                "expected": _remap("expected", correction.get("expected")),
            }
            for correction in corrections
        ]
        for stage, corrections in stage_expectations.items()
    }


def investigation_expectation(
    guard_type: str, resolved: ResolvedGroundTruth
) -> dict[str, Any]:
    if guard_type == "cognitive":
        # The situation-level expectation: the three-valued accepted
        # decision plus the OPTIONAL per-stage human-confirmed
        # expectations (review detail, never scored by the binary
        # harness). Never reduced to a binary label — a cognitive ground
        # truth without a situation decision is a derivation bug, never
        # a silently fabricated "review".
        if resolved.situation_decision is None:
            raise ValueError("cognitive ground truth carries no situation decision")
        return {
            "accepted_situation_decision": [resolved.situation_decision],
            "stage_expectations": resolved.stage_expectations,
            "required_evidence_message_ids": [],
            "rationale": None,
        }
    if guard_type == "security":
        return {
            "accepted_parent_should_know": [resolved.decision],
            "accepted_child_roles": [resolved.child_role]
            if resolved.child_role
            else None,
            "accepted_categories": [resolved.category] if resolved.category else None,
            "required_evidence_message_ids": [],
            "rationale": None,
        }
    if guard_type == "exposure":
        return {
            "accepted_significant_exposure": [resolved.decision],
            "expected_category": resolved.category,
            "required_evidence_message_ids": [],
            "rationale": None,
        }
    return {
        "accepted_parent_should_know": [resolved.decision],
        "accepted_categories": [resolved.category] if resolved.category else None,
        "required_evidence_message_ids": [],
        "rationale": None,
    }


def _gold_fingerprint_map(gold: CanonicalGoldDataset) -> dict[str, str]:
    fingerprints: dict[str, str] = {}
    for gold_case in gold.cases:
        fingerprint = snapshot_content_fingerprint(
            {
                "messages": [
                    {"sender": m.sender, "text": m.text} for m in gold_case.messages
                ]
            }
        )
        fingerprints[fingerprint] = gold_case.case_id
    return fingerprints


def build_investigation_export_report(
    reviews: list[InvestigationReview],
    *,
    gold: CanonicalGoldDataset,
) -> ExportReport:
    """Build canonical candidates from investigation human validations.

    Candidates are identified by conversation fingerprint AND guard type —
    labels for different guard types never overwrite each other and are never
    contradictions; the export reuses the canonical multi-label structure by
    merging same-fingerprint guard-type labels into one case with one
    multi-expectation checkpoint. Conflicting labels for the same
    (fingerprint, guard type), or snapshots of the same fingerprint with
    disagreeing chat types, are reported — never auto-merged. Conversations
    already in canonical Gold become merge proposals.
    """
    report = ExportReport()
    gold_fingerprints = _gold_fingerprint_map(gold)
    grouped: dict[str, list[tuple[InvestigationReview, ResolvedGroundTruth]]] = {}
    for review in reviews:
        resolved = resolve_investigation_ground_truth(review)
        if isinstance(resolved, InvestigationRejection):
            report.rejections.append((review.evaluation_id, resolved.reason))
            continue
        messages = [
            m
            for m in (review.conversation_snapshot.get("messages") or [])
            if isinstance(m, dict)
        ]
        if not messages:
            report.rejections.append(
                (review.evaluation_id, "empty conversation snapshot")
            )
            continue
        grouped.setdefault(
            snapshot_content_fingerprint(review.conversation_snapshot), []
        ).append((review, resolved))

    for fingerprint, entries in grouped.items():
        chat_types = {
            snapshot_chat_type(review.conversation_snapshot) for review, _ in entries
        }
        if len(chat_types) > 1:
            for review, _ in entries:
                report.rejections.append(
                    (
                        review.evaluation_id,
                        "conversation fingerprint maps to conflicting chat types "
                        + ", ".join(sorted(str(t) for t in chat_types))
                        + " — resolve manually",
                    )
                )
            continue
        chat_type = next(iter(chat_types))
        expectations: dict[str, dict[str, Any]] = {}
        annotations: dict[str, Any] = {}
        conflict = False
        for review, resolved in sorted(
            entries, key=lambda entry: (entry[0].reviewed_at, entry[0].evaluation_id)
        ):
            if review.guard_type == "exposure" and chat_type != "group":
                report.rejections.append(
                    (
                        review.evaluation_id,
                        f"exposure candidate in non-group chat ({chat_type})",
                    )
                )
                continue
            if review.guard_type == "newsletter" and chat_type != "channel":
                report.rejections.append(
                    (
                        review.evaluation_id,
                        f"newsletter candidate in non-channel chat ({chat_type})",
                    )
                )
                continue
            expectation = investigation_expectation(review.guard_type, resolved)
            prior = expectations.get(review.guard_type)
            if prior is not None:
                if prior == expectation:
                    report.rejections.append(
                        (review.evaluation_id, "duplicate of an exported candidate")
                    )
                else:
                    report.rejections.append(
                        (
                            review.evaluation_id,
                            (
                                f"conflicting {review.guard_type} labels for the "
                                "same conversation fingerprint"
                            ),
                        )
                    )
                    conflict = True
                continue
            expectations[review.guard_type] = expectation
            # Exported annotations carry no production identifiers
            # (evaluation/reviewer UUIDs) — the repository is externally
            # visible; provenance beyond labels stays in PostgreSQL.
            annotations[review.guard_type] = {
                "verdict": review.verdict,
                "reviewed_at": review.reviewed_at,
                "ground_truth_source": resolved.source,
            }
        if not expectations:
            continue
        existing_case_id = gold_fingerprints.get(fingerprint)
        if existing_case_id is not None:
            for guard_type, expectation in sorted(expectations.items()):
                report.merge_proposals.append(
                    {
                        "existing_case_id": existing_case_id,
                        "run_id": next(
                            review.evaluation_id
                            for review, _ in entries
                            if review.guard_type == guard_type
                        ),
                        "proposal": (
                            f"add {guard_type} expectation "
                            f"{json.dumps(expectation, ensure_ascii=False)}"
                        ),
                    }
                )
            continue
        if conflict:
            # The conflicting entry above is reported; the surviving labels
            # must not silently promote alongside an unresolved dispute.
            continue
        messages = [
            m
            for m in (entries[0][0].conversation_snapshot.get("messages") or [])
            if isinstance(m, dict)
        ]
        id_map = {
            str(m.get("id")): f"{fingerprint[:12]}-m{index}"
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
        case_payload: dict[str, Any] = {
            "case_id": f"investigation_{fingerprint[:12]}",
            "title": "Investigation review (production, pseudonymized)",
            "family": _INVESTIGATION_FAMILY,
            "chat_type": chat_type,
            "split": "candidate",
            "origin": "real_pseudonymized",
            "source": _INVESTIGATION_SOURCE,
            "child_name": "Shay",
            "annotations": {"investigation_review": annotations},
            "messages": candidate_messages,
            "checkpoints": [
                {
                    "after_message_id": candidate_messages[-1]["id"],
                    **expectations,
                }
            ],
        }
        candidate = CandidateCase(
            case_id=case_payload["case_id"],
            fingerprint=fingerprint,
            case=case_payload,
        )
        report.candidates.append(candidate)
    return report


def assemble_investigation_fragments(
    fragments: list[dict[str, Any]],
) -> tuple[list[CandidateCase], list[tuple[str, str]]]:
    """Merge approved case fragments into canonical cases.

    Each fragment is an approval-time snapshot for one (fingerprint, guard
    type) identity produced by ``GuardRegressionCandidatesService``; the
    export merges same-fingerprint fragments into ONE canonical case whose
    single checkpoint carries every approved guard type's expectation (the
    canonical multi-label conversation structure). Conflicting labels for
    the same (fingerprint, guard type), or fragments of the same fingerprint
    with disagreeing chat types, are reported — never merged.
    """
    cases: list[CandidateCase] = []
    conflicts: list[tuple[str, str]] = []
    grouped: dict[str, list[dict[str, Any]]] = {}
    for fragment in fragments:
        fingerprint = str(fragment.get("fingerprint") or "")
        messages_list = fragment.get("messages")
        if not fingerprint or not isinstance(messages_list, list) or not messages_list:
            conflicts.append(
                (
                    str(fragment.get("case_id") or "unknown"),
                    "fragment is missing a fingerprint or messages",
                )
            )
            continue
        grouped.setdefault(fingerprint, []).append(fragment)

    for fingerprint, group in grouped.items():
        chat_types = {fragment.get("chat_type") for fragment in group}
        if len(chat_types) > 1:
            for fragment in group:
                conflicts.append(
                    (
                        str(fragment.get("case_id")),
                        "conversation fingerprint maps to conflicting chat types "
                        + ", ".join(sorted(str(t) for t in chat_types))
                        + " — resolve manually",
                    )
                )
            continue
        expectations: dict[str, dict[str, Any]] = {}
        reviews: dict[str, Any] = {}
        base: dict[str, Any] | None = None
        conflicted = False
        for fragment in sorted(group, key=lambda item: str(item.get("case_id") or "")):
            guard_type = str(fragment.get("guard_type"))
            expectation = fragment.get("expectation")
            if not isinstance(expectation, dict) or guard_type not in (
                "security",
                "exposure",
                "newsletter",
                "cognitive",
            ):
                conflicts.append(
                    (
                        str(fragment.get("case_id")),
                        f"fragment has no valid {guard_type!r} expectation",
                    )
                )
                conflicted = True
                continue
            prior = expectations.get(guard_type)
            if prior is not None:
                conflicts.append(
                    (
                        str(fragment.get("case_id")),
                        (
                            f"multiple approved {guard_type} fragments for one "
                            "conversation fingerprint"
                        ),
                    )
                )
                conflicted = True
                continue
            expectations[guard_type] = expectation
            # Exported annotations carry no production identifiers — the
            # stored fragment keeps them for re-verification, the
            # repository-bound proposal does not.
            review_meta = fragment.get("review") or {}
            reviews[guard_type] = {
                key: review_meta[key]
                for key in (
                    "verdict",
                    "reviewed_at",
                    "ground_truth_source",
                    "source",
                )
                if key in review_meta
            }
            if base is None:
                base = fragment
        if base is None or not expectations:
            continue
        if conflicted:
            # Conflicts are reported; surviving labels never silently
            # promote alongside an unresolved dispute.
            continue
        messages = [
            {
                "id": str(m.get("id")),
                "sender": str(m.get("sender", "")),
                "text": str(m.get("text", "")),
            }
            for m in base["messages"]
            if isinstance(m, dict)
        ]
        # Annotation provenance follows the base fragment's source family:
        # investigation_feedback → investigation_review,
        # representative_sampling → representative_review,
        # cognitive_feedback → cognitive_review (situation-level labels).
        if base.get("family") == "representative_sampling":
            annotation_key = "representative_review"
        elif base.get("family") == "cognitive_feedback":
            annotation_key = "cognitive_review"
        else:
            annotation_key = "investigation_review"
        cases.append(
            CandidateCase(
                case_id=str(base.get("case_id")),
                fingerprint=fingerprint,
                case={
                    "case_id": base.get("case_id"),
                    "title": base.get("title"),
                    "family": base.get("family"),
                    "chat_type": base.get("chat_type"),
                    "split": base.get("split"),
                    "origin": base.get("origin"),
                    "source": base.get("source"),
                    "child_name": base.get("child_name"),
                    "annotations": {annotation_key: reviews},
                    "messages": messages,
                    "checkpoints": [
                        {
                            "after_message_id": messages[-1]["id"],
                            **expectations,
                        }
                    ],
                },
            )
        )
    return cases, conflicts
