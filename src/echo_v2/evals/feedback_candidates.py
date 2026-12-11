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
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from echo_v2.domain.guard_parent_feedback_review import REVIEW_SCHEMA_VERSION
from echo_v2.evals.canonical import (
    CANONICAL_SCHEMA_VERSION,
    CanonicalGoldDataset,
    _parse_case,
    validate_canonical_dataset,
)
from echo_v2.services.guard_parent_feedback_review_payload import (
    snapshot_content_fingerprint,
)

__all__ = [
    "ExportLangSmithClient",
    "ExportReport",
    "QueueAnnotation",
    "RepresentativeReview",
    "build_export_report",
    "build_representative_export_report",
    "dump_proposal",
    "fetch_completed_annotations",
    "validate_candidates_against_gold",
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


@dataclass(frozen=True)
class RepresentativeReview:
    """One labeled representative sample resolved from PostgreSQL.

    PostgreSQL is the single source of truth for human labels and
    corrections; ``conversation_snapshot`` is the deserialized,
    sanitized evaluation ``serialized_input`` (byte-exact analyzer
    input). Samples whose evaluation has aged out of the retention
    window are reported as unexportable rather than fabricated.
    """

    sample_id: str
    guard_type: str
    label: str
    conversation_snapshot: dict[str, Any]


def build_representative_export_report(
    reviews: list[RepresentativeReview],
    *,
    gold: CanonicalGoldDataset,
) -> ExportReport:
    """Build canonical candidates from representative-sourced reviews.

    Decisions come from the CURRENT PostgreSQL labels (corrections are
    picked up automatically on re-export). ``insufficient_information``
    labels are rejected explicitly (never a Gold expectation).
    Decision-only Security candidates are valid (``accepted_child_roles``
    is optional in the canonical schema); Exposure candidates must be
    group chats. Duplicate conversations (already in canonical Gold or
    within this pass) become merge proposals or are skipped —
    conflicting labels are reported, never auto-merged.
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

    for review in reviews:
        if review.label == "insufficient_information":
            report.rejections.append(
                (
                    review.sample_id,
                    "insufficient_information label — never a Gold expectation",
                )
            )
            continue
        snapshot = review.conversation_snapshot
        messages = [m for m in (snapshot.get("messages") or []) if isinstance(m, dict)]
        if not messages:
            report.rejections.append((review.sample_id, "empty conversation snapshot"))
            continue
        chat_type = (snapshot.get("chat") or {}).get("type")
        if review.guard_type == "exposure" and chat_type != "group":
            report.rejections.append(
                (
                    review.sample_id,
                    f"exposure candidate in non-group chat ({chat_type})",
                )
            )
            continue
        fingerprint = snapshot_content_fingerprint(snapshot)
        decision_value = _decision_value(review.label)

        expectation: dict[str, Any]
        if review.guard_type == "security":
            expectation = {
                "accepted_parent_should_know": [decision_value],
                "accepted_child_roles": None,
                "required_evidence_message_ids": [],
                "rationale": None,
            }
            checkpoint_key = "security"
        else:
            expectation = {
                "accepted_significant_exposure": [decision_value],
                "expected_category": None,
                "required_evidence_message_ids": [],
                "rationale": None,
            }
            checkpoint_key = "exposure"

        existing_case_id = gold_fingerprints.get(fingerprint)
        if existing_case_id is not None:
            report.merge_proposals.append(
                {
                    "existing_case_id": existing_case_id,
                    "run_id": review.sample_id,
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
                        review.sample_id,
                        f"conflicting labels for conversation of {prior.case_id}",
                    )
                )
            else:
                report.rejections.append(
                    (review.sample_id, "duplicate of an exported candidate")
                )
            continue

        snapshot_ids = [str(m.get("id")) for m in messages]
        id_map = {
            original: f"{fingerprint[:12]}-m{index}"
            for index, original in enumerate(snapshot_ids)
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
            "case_id": f"representative_{fingerprint[:12]}",
            "title": "Representative review (production, pseudonymized)",
            "family": "representative_sampling",
            "chat_type": chat_type,
            "split": "candidate",
            "origin": "real_pseudonymized",
            "source": _SOURCE,
            "child_name": "Shay",
            "annotations": {
                "representative_review": {
                    "sample_id": review.sample_id,
                    "guard_type": review.guard_type,
                    "snapshot_completeness": "exact",
                    "reviewed_decision": review.label,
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
