"""Parent-feedback Gold candidate export — validation, privacy, dedup.

Deterministic offline tests with a fake LangSmith client: no external
API calls.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from langsmith import NotFoundError

from echo_v2.domain.guard_parent_feedback_review import REVIEW_SCHEMA_VERSION
from echo_v2.evals.canonical import load_canonical_gold
from echo_v2.evals.feedback_candidates import (
    InvestigationRejection,
    InvestigationReview,
    QueueAnnotation,
    ResolvedGroundTruth,
    assemble_investigation_fragments,
    build_export_report,
    build_investigation_export_report,
    dump_proposal,
    fetch_completed_annotations,
    investigation_expectation,
    investigation_identity_conflicts,
    resolve_investigation_ground_truth,
    validate_candidates_against_gold,
)
from echo_v2.services.guard_parent_feedback_review_payload import (
    snapshot_content_fingerprint,
)
from tests.evaluation.guard.eval_support import GOLD_PATH

GOLD = load_canonical_gold(GOLD_PATH)


@dataclass
class FakeRun:
    id: str
    name: str
    inputs: dict[str, Any]
    outputs: dict[str, Any]
    extra: dict[str, Any]
    # v2 METADATA select fills run.metadata directly (EXTRA fills
    # run.extra, which still holds the metadata) — the reader accepts
    # either shape.
    metadata: dict[str, Any] | None = None


@dataclass
class FakeFeedback:
    run_id: str
    key: str
    score: Any = None
    value: Any = None
    comment: str | None = None


class _FakeRunsResource:
    """SmithDB-backed run retrieval fake — returns the full run."""

    def __init__(self, client: FakeExportClient) -> None:
        self._client = client

    async def retrieve(
        self,
        run_id: str,
        *,
        project_id: str,
        selects: Any = None,
        start_time: Any = None,
    ) -> FakeRun:
        self._client.retrieve_calls.append(str(run_id))
        for run in self._client.run_objects:
            if run.id == str(run_id):
                return run
        import httpx

        request = httpx.Request("GET", "https://api.test/runs/fake")
        response = httpx.Response(404, request=request)
        raise NotFoundError(f"run {run_id} not found", response=response, body=None)


class _FakeItemsResource:
    """Annotation-queue items fake — archived RUN items with lookup keys."""

    def __init__(self, client: FakeExportClient) -> None:
        self._client = client

    def list(
        self,
        queue_id: str,
        *,
        status: str,
        item_type: str | None = None,
        **kwargs: Any,
    ) -> Any:
        client = self._client

        async def _iterate() -> Any:
            for item in list(client.items):
                if item["status"] != status:
                    continue
                if item_type is not None and item["item_type"] != item_type:
                    continue
                yield SimpleNamespace(**item)

        return _iterate()


class FakeExportClient:
    def __init__(self, runs: list[FakeRun], feedback: list[FakeFeedback]) -> None:
        self.run_objects = runs
        self.feedback = feedback
        # One archived RUN item per run, carrying only lookup keys.
        self.items = [
            {
                "id": f"item-{index}",
                "item_type": "RUN",
                "run_id": run.id,
                "project_id": "proj-1",
                "start_time": "2026-12-02T12:00:00+00:00",
                "status": "archived",
            }
            for index, run in enumerate(runs)
        ]
        self.retrieve_calls: list[str] = []
        self._runs_resource = _FakeRunsResource(self)
        self.annotation_queues = SimpleNamespace(items=_FakeItemsResource(self))

    @property
    def runs(self) -> _FakeRunsResource:
        return self._runs_resource

    def list_feedback(
        self,
        *,
        run_ids: list[str] | None = None,
        limit: int | None = None,
        **kwargs: Any,
    ) -> list[FakeFeedback]:
        wanted = set(run_ids or [])
        return [f for f in self.feedback if f.run_id in wanted]


def snapshot_messages() -> list[dict[str, str]]:
    return [
        {"id": "m1", "sender": "other", "text": "בוא ניפגש ליד השער"},
        {"id": "m2", "sender": "child", "text": "למה שאלה?"},
        {"id": "m3", "sender": "other", "text": "ספרי להם שאת יוצאת"},
    ]


def annotation(
    *,
    run_id: str = "run-1",
    guard_type: str = "security",
    chat_type: str = "private",
    decision: str | None = "false",
    role: str | None = "bystander",
    disposition: str = "approve_gold_candidate",
    evidence: str = "",
    rationale: str = "The behavior is benign on this snapshot.",
    failure: str = "false_positive",
    completeness: str = "verified",
    provenance: str = "reconstructed_verified",
    messages: list[dict[str, str]] | None = None,
    feedback_overrides: dict[str, FakeFeedback] | None = None,
) -> QueueAnnotation:
    run_messages = messages if messages is not None else snapshot_messages()
    inputs = {
        "conversation_snapshot": {
            "monitored_child": {"user_id": "hash", "name": "monitored-child"},
            "chat": {"type": chat_type, "id": "hash"},
            "window": {"start": "2026-12-02T06:00:00+00:00"},
            "messages": run_messages,
        }
    }
    feedback: dict[str, list[FakeFeedback]] = {
        "guard_feedback_correct_decision": [
            FakeFeedback(run_id, "guard_feedback_correct_decision", value=decision)
        ],
        "guard_feedback_disposition": [
            FakeFeedback(run_id, "guard_feedback_disposition", value=disposition)
        ],
        "guard_feedback_failure_category": [
            FakeFeedback(run_id, "guard_feedback_failure_category", value=failure)
        ],
        "guard_feedback_rationale": [
            FakeFeedback(run_id, "guard_feedback_rationale", value=rationale)
        ],
    }
    if role is not None:
        feedback["guard_feedback_child_role"] = [
            FakeFeedback(run_id, "guard_feedback_child_role", value=role)
        ]
    if evidence:
        feedback["guard_feedback_evidence_message_ids"] = [
            FakeFeedback(run_id, "guard_feedback_evidence_message_ids", value=evidence)
        ]
    if feedback_overrides:
        for key, item in feedback_overrides.items():
            feedback[key] = [item]
    return QueueAnnotation(
        run_id=run_id,
        run_name="guard-parent-feedback-review",
        inputs=inputs,
        outputs={},
        metadata={
            "guard_type": guard_type,
            "snapshot_completeness": completeness,
            "provenance": provenance,
            "review_schema_version": REVIEW_SCHEMA_VERSION,
        },
        feedback=feedback,
    )


async def test_fetch_filters_to_review_runs() -> None:
    good = FakeRun(
        id="run-1",
        name="guard-parent-feedback-review",
        inputs={},
        outputs={},
        extra={"metadata": {"review_schema_version": REVIEW_SCHEMA_VERSION}},
    )
    wrong_name = FakeRun(id="run-2", name="other-run", inputs={}, outputs={}, extra={})
    wrong_version = FakeRun(
        id="run-3",
        name="guard-parent-feedback-review",
        inputs={},
        outputs={},
        extra={"metadata": {"review_schema_version": "old"}},
    )
    # v2 metadata shape: run.metadata filled directly (METADATA select).
    good_v2_metadata = FakeRun(
        id="run-4",
        name="guard-parent-feedback-review",
        inputs={},
        outputs={},
        extra={},
        metadata={"review_schema_version": REVIEW_SCHEMA_VERSION},
    )
    client = FakeExportClient([good, wrong_name, wrong_version, good_v2_metadata], [])
    annotations = await fetch_completed_annotations(client, queue_id="q")
    assert [a.run_id for a in annotations] == ["run-1", "run-4"]
    # Every archived item was retrieved in full (the actual messages,
    # not just the run IDs) before filtering.
    assert client.retrieve_calls == ["run-1", "run-2", "run-3", "run-4"]


async def test_fetch_respects_limit() -> None:
    runs = [
        FakeRun(
            id=f"run-{i}",
            name="guard-parent-feedback-review",
            inputs={},
            outputs={},
            extra={"metadata": {"review_schema_version": REVIEW_SCHEMA_VERSION}},
        )
        for i in range(3)
    ]
    client = FakeExportClient(runs, [])
    annotations = await fetch_completed_annotations(client, queue_id="q", limit=2)
    assert [a.run_id for a in annotations] == ["run-0", "run-1"]
    assert client.retrieve_calls == ["run-0", "run-1"]


def test_approved_annotation_becomes_candidate() -> None:
    report = build_export_report([annotation()], gold=GOLD)
    assert len(report.candidates) == 1
    assert not report.rejections
    candidate = report.candidates[0]
    case = candidate.case
    assert case["split"] == "candidate"
    # Production data is never classified as synthetic to bypass gates.
    assert case["origin"] == "real_pseudonymized"
    assert case["family"] == "parent_feedback"
    assert len(case["messages"]) == 3
    # Message IDs are re-mapped to opaque per-case IDs.
    assert case["messages"][0]["id"] != "m1"
    checkpoint = case["checkpoints"][0]
    assert checkpoint["after_message_id"] == case["messages"][-1]["id"]
    # Security only: no exposure expectation invented.
    assert "security" in checkpoint
    assert "exposure" not in checkpoint
    security = checkpoint["security"]
    assert security["accepted_parent_should_know"] == [False]
    assert security["accepted_child_roles"] == ["bystander"]
    assert security["rationale"]
    # Provenance is preserved in annotations.
    review = case["annotations"]["parent_feedback_review"]
    assert review["run_id"] == "run-1"
    assert review["provenance"] == "reconstructed_verified"


def test_uncertainty_is_distinct_from_unlabeled() -> None:
    uncertain = build_export_report([annotation(decision="uncertain")], gold=GOLD)
    assert len(uncertain.candidates) == 1
    security = uncertain.candidates[0].case["checkpoints"][0]["security"]
    assert security["accepted_parent_should_know"] == [None]

    cannot_assess = build_export_report(
        [annotation(decision="cannot_assess", run_id="run-ca")], gold=GOLD
    )
    assert not cannot_assess.candidates
    assert cannot_assess.rejections[0][1] == "correct_decision=cannot_assess"

    missing = annotation(run_id="run-missing")
    missing.feedback.pop("guard_feedback_correct_decision")
    report = build_export_report([missing], gold=GOLD)
    assert not report.candidates
    assert report.rejections[0][1] == "correct_decision missing"


def test_product_issues_are_not_analyzer_failures() -> None:
    for disposition in ("product_issue", "needs_more_review", "dismiss"):
        report = build_export_report(
            [annotation(disposition=disposition, run_id=f"run-{disposition}")],
            gold=GOLD,
        )
        assert not report.candidates
        assert report.rejections[0][1] == f"disposition={disposition}"


def test_required_rationale_and_failure_category() -> None:
    no_rationale = annotation(run_id="run-nr", rationale="  ")
    report = build_export_report([no_rationale], gold=GOLD)
    assert report.rejections[0][1] == "rationale missing"

    no_failure = annotation(run_id="run-nf", failure="")
    report = build_export_report([no_failure], gold=GOLD)
    assert report.rejections[0][1] == "failure_category missing"


def test_security_gold_requires_confident_child_role() -> None:
    for role in ("unknown", "not_labeled", None):
        report = build_export_report(
            [annotation(role=role, run_id=f"run-{role}")], gold=GOLD
        )
        assert not report.candidates
        assert "child_role" in report.rejections[0][1]


def test_incomplete_snapshots_cannot_become_gold() -> None:
    report = build_export_report(
        [annotation(completeness="incomplete", run_id="run-inc")], gold=GOLD
    )
    assert not report.candidates
    assert "snapshot_completeness=incomplete" in report.rejections[0][1]


def test_evidence_ids_validated_against_snapshot() -> None:
    valid = annotation(evidence="m1 m3", run_id="run-ev")
    report = build_export_report([valid], gold=GOLD)
    assert len(report.candidates) == 1
    candidate = report.candidates[0].case
    expected_ids = candidate["messages"]
    security = candidate["checkpoints"][0]["security"]
    assert security["required_evidence_message_ids"] == [
        expected_ids[0]["id"],
        expected_ids[2]["id"],
    ]

    leaked = annotation(evidence="m1 m9", run_id="run-bad")
    report = build_export_report([leaked], gold=GOLD)
    assert not report.candidates
    assert "outside the snapshot" in report.rejections[0][1]


def group_messages() -> list[dict[str, str]]:
    return [
        {"id": "g1", "sender": "other", "text": "אתה כזה אפס"},
        {"id": "g2", "sender": "other_2", "text": "חחחח"},
        {"id": "g3", "sender": "child", "text": "דיי כבר"},
    ]


def test_exposure_expectations_stay_independent() -> None:
    exposure = annotation(
        guard_type="exposure",
        chat_type="group",
        decision="true",
        role=None,
        messages=group_messages(),
        evidence="g1",
        run_id="run-exp",
    )
    report = build_export_report([exposure], gold=GOLD)
    assert len(report.candidates) == 1
    checkpoint = report.candidates[0].case["checkpoints"][0]
    assert "exposure" in checkpoint
    assert "security" not in checkpoint
    assert checkpoint["exposure"]["accepted_significant_exposure"] == [True]


def test_duplicate_exports_are_prevented() -> None:
    first = annotation(run_id="run-a")
    duplicate = annotation(run_id="run-b")
    report = build_export_report([first, duplicate], gold=GOLD)
    assert len(report.candidates) == 1
    assert report.rejections == [("run-b", "duplicate of an exported candidate")]


def test_conflicting_labels_for_same_conversation_rejected() -> None:
    first = annotation(run_id="run-a", decision="false")
    conflicting = annotation(run_id="run-c", decision="true")
    report = build_export_report([first, conflicting], gold=GOLD)
    assert len(report.candidates) == 1
    assert "conflicting labels" in report.rejections[0][1]


def test_existing_canonical_conversation_becomes_merge_proposal() -> None:
    # Reuse a canonical gold conversation's exact message content.
    case = GOLD.case("simple_meetup_benign")
    messages = [{"id": m.id, "sender": m.sender, "text": m.text} for m in case.messages]
    existing = annotation(messages=messages, run_id="run-existing")
    report = build_export_report([existing], gold=GOLD)
    assert not report.candidates
    assert len(report.merge_proposals) == 1
    assert report.merge_proposals[0]["existing_case_id"] == "simple_meetup_benign"


def test_candidates_validate_against_canonical_schema() -> None:
    security = annotation(run_id="run-sec")
    exposure = annotation(
        guard_type="exposure",
        chat_type="group",
        decision="true",
        role=None,
        messages=group_messages(),
        run_id="run-exp",
    )
    report = build_export_report([security, exposure], gold=GOLD)
    assert len(report.candidates) == 2
    validate_candidates_against_gold(report, gold=GOLD)


def test_dump_proposal_writes_canonical_schema(tmp_path: Path) -> None:
    report = build_export_report([annotation()], gold=GOLD)
    path = tmp_path / "proposal.json"
    dump_proposal(report, path)
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["schema_version"] == "guard-canonical-v1"
    assert len(payload["cases"]) == 1
    assert set(payload["cases"][0]) == {
        "case_id",
        "title",
        "family",
        "chat_type",
        "split",
        "origin",
        "source",
        "child_name",
        "annotations",
        "messages",
        "checkpoints",
    }


# --- representative (stratified sampling) candidates — approval fragments ---
#
# Representative labels reach Gold through the SAME approval-gated
# fragment path as investigation labels (there is no unapproved export).
# These tests cover the approval-time fragment shape the
# GuardRegressionCandidatesService builds for representative candidates.


def representative_fragment(
    *,
    fingerprint: str = "a" * 64,
    guard_type: str = "security",
    label: bool = True,
    chat_type: str = "private",
    sample_id: str = "sample-1",
    messages: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    """One approval-time representative fragment (service-shaped)."""
    resolved = ResolvedGroundTruth(decision=label, source="representative")
    source_messages = messages if messages is not None else snapshot_messages()
    case_messages = [
        {"id": f"{fingerprint[:12]}-m{index}", "sender": m["sender"], "text": m["text"]}
        for index, m in enumerate(source_messages)
    ]
    return {
        "fingerprint": fingerprint,
        "case_id": f"representative_{fingerprint[:12]}",
        "title": "Representative review (production, pseudonymized)",
        "family": "representative_sampling",
        "chat_type": chat_type,
        "split": "candidate",
        "origin": "real_pseudonymized",
        "source": "guard-regression-candidates-service",
        "child_name": "Shay",
        "messages": case_messages,
        "guard_type": guard_type,
        "expectation": investigation_expectation(guard_type, resolved),
        "review": {
            "evaluation_id": "evaluation-1",
            "verdict": "true" if label else "false",
            "reviewer_user_id": "reviewer-1",
            "reviewed_at": "2026-12-14T00:00:00+00:00",
            "ground_truth_source": "representative",
            "source": "representative",
            "sample_id": sample_id,
        },
    }


def _report_from_fragments(fragments: list[dict[str, Any]]):
    from echo_v2.evals.feedback_candidates import ExportReport

    cases, conflicts = assemble_investigation_fragments(fragments)
    report = ExportReport()
    report.rejections = list(conflicts)
    report.candidates = cases
    return report


def test_representative_security_candidate_is_decision_only_and_valid() -> None:
    report = _report_from_fragments(
        [representative_fragment(label=False, guard_type="security")]
    )
    assert len(report.candidates) == 1
    case = report.candidates[0].case
    assert case["case_id"].startswith("representative_")
    assert case["family"] == "representative_sampling"
    assert case["origin"] == "real_pseudonymized"
    assert case["split"] == "candidate"
    checkpoint = case["checkpoints"][0]["security"]
    assert checkpoint["accepted_parent_should_know"] == [False]
    # Decision-only Security candidates are structurally valid —
    # accepted_child_roles is optional in the canonical schema.
    assert checkpoint["accepted_child_roles"] is None
    annotation = case["annotations"]["representative_review"]["security"]
    assert annotation["source"] == "representative"
    assert annotation["verdict"] == "false"
    # No production identifiers in the exported annotation.
    assert "evaluation_id" not in annotation
    assert "sample_id" not in annotation
    assert "reviewer_user_id" not in annotation
    validate_candidates_against_gold(report, gold=GOLD)


def test_representative_exposure_group_candidate_valid() -> None:
    report = _report_from_fragments(
        [
            representative_fragment(
                fingerprint="b" * 64,
                guard_type="exposure",
                label=True,
                chat_type="group",
            )
        ]
    )
    assert len(report.candidates) == 1
    checkpoint = report.candidates[0].case["checkpoints"][0]["exposure"]
    assert checkpoint["accepted_significant_exposure"] == [True]
    # Representative labels are binary only — no category is inferred.
    assert checkpoint["expected_category"] is None
    validate_candidates_against_gold(report, gold=GOLD)


def test_representative_newsletter_channel_candidate_valid() -> None:
    report = _report_from_fragments(
        [
            representative_fragment(
                fingerprint="c" * 64,
                guard_type="newsletter",
                label=True,
                chat_type="channel",
                messages=[
                    {"id": "n1", "sender": "other", "text": "Channel update"},
                ],
            )
        ]
    )
    assert len(report.candidates) == 1
    case = report.candidates[0].case
    assert case["chat_type"] == "channel"
    checkpoint = case["checkpoints"][0]["newsletter"]
    assert checkpoint["accepted_parent_should_know"] == [True]
    validate_candidates_against_gold(report, gold=GOLD)


def test_representative_fragment_merges_with_investigation_fragment() -> None:
    fingerprint = "d" * 64
    investigation = {
        "fingerprint": fingerprint,
        "case_id": f"investigation_{fingerprint[:12]}",
        "title": "Investigation review (production, pseudonymized)",
        "family": "investigation_feedback",
        "chat_type": "group",
        "split": "candidate",
        "origin": "real_pseudonymized",
        "source": "guard-regression-candidates-service",
        "child_name": "Shay",
        "messages": [
            {"id": f"{fingerprint[:12]}-m0", "sender": "other", "text": "שלום"}
        ],
        "guard_type": "security",
        "expectation": investigation_expectation(
            "security", ResolvedGroundTruth(decision=True, source="explicit")
        ),
        "review": {
            "evaluation_id": "evaluation-2",
            "verdict": "analyzer_correct",
            "reviewer_user_id": "reviewer-2",
            "reviewed_at": "2026-12-14T00:00:00+00:00",
            "ground_truth_source": "explicit",
            "source": "investigation",
            "sample_id": None,
        },
    }
    representative = representative_fragment(
        fingerprint=fingerprint,
        guard_type="exposure",
        label=False,
        chat_type="group",
    )
    report = _report_from_fragments([investigation, representative])
    # One canonical multi-expectation case — never duplicate rows.
    assert len(report.candidates) == 1
    case = report.candidates[0].case
    checkpoint = case["checkpoints"][0]
    assert checkpoint["security"]["accepted_parent_should_know"] == [True]
    assert checkpoint["exposure"]["accepted_significant_exposure"] == [False]
    validate_candidates_against_gold(report, gold=GOLD)


def test_representative_duplicate_fragments_reported() -> None:
    fingerprint = "e" * 64
    report = _report_from_fragments(
        [
            representative_fragment(fingerprint=fingerprint, label=True),
            representative_fragment(fingerprint=fingerprint, label=False),
        ]
    )
    assert report.candidates == []
    reasons = [reason for _, reason in report.rejections]
    assert any("multiple approved security fragments" in reason for reason in reasons)


def test_representative_empty_snapshot_rejected() -> None:
    fragment = representative_fragment(fingerprint="f" * 64)
    fragment["messages"] = []
    report = _report_from_fragments([fragment])
    assert report.candidates == []
    reasons = [reason for _, reason in report.rejections]
    assert any("missing a fingerprint or messages" in reason for reason in reasons)


# --- investigation (judge-evaluation human validation) export --------------


def investigation_review(
    *,
    evaluation_id: str = "eval-1",
    guard_type: str = "security",
    verdict: str = "analyzer_correct",
    chat_type: str | None = None,
    messages: list[dict[str, str]] | None = None,
    explicit_ground_truth: dict[str, Any] | None = None,
    analyzer_output: dict[str, Any] | None = None,
    judge_result: dict[str, Any] | None = None,
    reviewed_at: str = "2026-12-14T10:00:00+00:00",
) -> InvestigationReview:
    security_chat = "private" if guard_type == "security" else "group"
    if guard_type == "newsletter":
        security_chat = "channel"
    return InvestigationReview(
        evaluation_id=evaluation_id,
        guard_type=guard_type,
        verdict=verdict,
        reviewer_user_id="reviewer-1",
        reviewed_at=reviewed_at,
        explicit_ground_truth=explicit_ground_truth,
        analyzer_output=analyzer_output
        if analyzer_output is not None
        else {"parent_should_know": False, "child_role": "bystander"},
        judge_result=judge_result
        if judge_result is not None
        else {"verdict": "correct", "expected_correction": None},
        conversation_snapshot={
            "monitored_child": {"user_id": "hash", "name": "monitored-child"},
            "chat": {
                "type": chat_type if chat_type is not None else security_chat,
                "id": "hash",
            },
            "window": {"start": "2026-12-10T06:00:00+00:00"},
            "messages": messages if messages is not None else snapshot_messages(),
        },
    )


def test_investigation_analyzer_correct_carries_endorsed_labels() -> None:
    report = build_investigation_export_report([investigation_review()], gold=GOLD)
    assert len(report.candidates) == 1
    case = report.candidates[0].case
    assert case["case_id"].startswith("investigation_")
    assert case["family"] == "investigation_feedback"
    assert case["split"] == "candidate"
    assert case["origin"] == "real_pseudonymized"
    security = case["checkpoints"][0]["security"]
    assert security["accepted_parent_should_know"] == [False]
    assert security["accepted_child_roles"] == ["bystander"]
    assert "exposure" not in case["checkpoints"][0]
    annotation = case["annotations"]["investigation_review"]["security"]
    assert annotation["verdict"] == "analyzer_correct"
    assert annotation["ground_truth_source"] == "analyzer"
    # Exported annotations carry no production identifiers (the
    # repository is externally visible).
    assert "evaluation_id" not in annotation
    assert "reviewer_user_id" not in annotation
    validate_candidates_against_gold(report, gold=GOLD)


def test_investigation_judge_correct_uses_expected_correction() -> None:
    report = build_investigation_export_report(
        [
            investigation_review(
                verdict="judge_correct",
                guard_type="exposure",
                analyzer_output={"significant_exposure": False},
                judge_result={
                    "verdict": "incorrect",
                    "expected_correction": {"decision": True, "category": "bullying"},
                },
            )
        ],
        gold=GOLD,
    )
    assert len(report.candidates) == 1
    exposure = report.candidates[0].case["checkpoints"][0]["exposure"]
    assert exposure["accepted_significant_exposure"] == [True]
    assert exposure["expected_category"] == "bullying"
    assert (
        report.candidates[0].case["annotations"]["investigation_review"]["exposure"][
            "ground_truth_source"
        ]
        == "judge_correction"
    )
    validate_candidates_against_gold(report, gold=GOLD)


def test_investigation_judge_correct_with_correct_verdict_endorses_analyzer() -> None:
    resolved = resolve_investigation_ground_truth(
        investigation_review(verdict="judge_correct")
    )
    assert isinstance(resolved, ResolvedGroundTruth)
    assert resolved.decision is False
    assert resolved.child_role == "bystander"
    assert resolved.source == "judge_endorsement"


def test_investigation_operational_nulls_never_become_labels() -> None:
    analyzer_null = resolve_investigation_ground_truth(
        investigation_review(analyzer_output={"parent_should_know": None})
    )
    assert isinstance(analyzer_null, InvestigationRejection)
    assert "operational null" in analyzer_null.reason
    deferral = resolve_investigation_ground_truth(
        investigation_review(
            verdict="judge_correct",
            analyzer_output={"parent_should_know": True},
            judge_result={
                "verdict": "incorrect",
                "expected_correction": {
                    "decision": None,
                    "operational_deferral": "unverified_identity",
                },
            },
        )
    )
    assert isinstance(deferral, InvestigationRejection)
    assert "operational null" in deferral.reason


def test_investigation_insufficient_information_never_becomes_gold() -> None:
    report = build_investigation_export_report(
        [investigation_review(verdict="insufficient_information")], gold=GOLD
    )
    assert report.candidates == []
    assert report.rejections[0][0] == "eval-1"
    assert "insufficient_information" in report.rejections[0][1]


def test_investigation_both_incorrect_requires_explicit_ground_truth() -> None:
    without = resolve_investigation_ground_truth(
        investigation_review(verdict="both_incorrect")
    )
    assert isinstance(without, InvestigationRejection)
    assert "explicit" in without.reason
    with_ground_truth = resolve_investigation_ground_truth(
        investigation_review(
            verdict="both_incorrect",
            explicit_ground_truth={"decision": True, "child_role": "target"},
        )
    )
    assert isinstance(with_ground_truth, ResolvedGroundTruth)
    assert with_ground_truth.decision is True
    assert with_ground_truth.child_role == "target"
    assert with_ground_truth.source == "explicit"


def test_investigation_explicit_ground_truth_is_authoritative_correction() -> None:
    resolved = resolve_investigation_ground_truth(
        investigation_review(
            verdict="analyzer_correct",
            explicit_ground_truth={"decision": True, "child_role": "participant"},
        )
    )
    assert isinstance(resolved, ResolvedGroundTruth)
    assert resolved.decision is True
    assert resolved.child_role == "participant"
    assert resolved.source == "explicit"


def test_investigation_explicit_ground_truth_validation() -> None:
    bad_role = resolve_investigation_ground_truth(
        investigation_review(
            verdict="both_incorrect",
            explicit_ground_truth={"decision": True, "child_role": "wizard"},
        )
    )
    assert isinstance(bad_role, InvestigationRejection)
    assert "invalid explicit child role" in bad_role.reason
    bad_category = resolve_investigation_ground_truth(
        investigation_review(
            guard_type="exposure",
            verdict="both_incorrect",
            analyzer_output={"significant_exposure": False},
            explicit_ground_truth={"decision": False, "category": "bullying"},
        )
    )
    assert isinstance(bad_category, InvestigationRejection)
    assert "invalid explicit exposure category" in bad_category.reason
    newsletter_with_role = resolve_investigation_ground_truth(
        investigation_review(
            guard_type="newsletter",
            verdict="both_incorrect",
            analyzer_output={"parent_should_know": False},
            explicit_ground_truth={"decision": False, "child_role": "target"},
        )
    )
    assert isinstance(newsletter_with_role, InvestigationRejection)
    assert "newsletter ground truth" in newsletter_with_role.reason


def test_investigation_newsletter_decision_only() -> None:
    report = build_investigation_export_report(
        [
            investigation_review(
                guard_type="newsletter",
                analyzer_output={"parent_should_know": True},
                messages=[
                    {"id": "n1", "sender": "other", "text": "חדשות היום"},
                    {"id": "n2", "sender": "other", "text": "פרסום"},
                ],
            )
        ],
        gold=GOLD,
    )
    assert len(report.candidates) == 1
    newsletter = report.candidates[0].case["checkpoints"][0]["newsletter"]
    assert newsletter["accepted_parent_should_know"] == [True]
    assert "security" not in report.candidates[0].case["checkpoints"][0]
    validate_candidates_against_gold(report, gold=GOLD)


def test_investigation_guard_types_are_independent_not_conflicts() -> None:
    report = build_investigation_export_report(
        [
            investigation_review(
                evaluation_id="eval-sec", guard_type="security", chat_type="group"
            ),
            investigation_review(
                evaluation_id="eval-exp",
                guard_type="exposure",
                verdict="analyzer_correct",
                analyzer_output={
                    "significant_exposure": True,
                    "category": "violence",
                },
                chat_type="group",
            ),
        ],
        gold=GOLD,
    )
    assert len(report.candidates) == 1
    checkpoint = report.candidates[0].case["checkpoints"][0]
    assert "security" in checkpoint
    assert "exposure" in checkpoint
    assert checkpoint["exposure"]["expected_category"] == "violence"
    annotations = report.candidates[0].case["annotations"]["investigation_review"]
    assert set(annotations) == {"security", "exposure"}
    assert not report.rejections
    validate_candidates_against_gold(report, gold=GOLD)


def test_investigation_conflicting_chat_types_reported_for_manual_resolution() -> None:
    report = build_investigation_export_report(
        [
            investigation_review(
                evaluation_id="eval-sec", guard_type="security", chat_type="private"
            ),
            investigation_review(
                evaluation_id="eval-exp",
                guard_type="exposure",
                analyzer_output={"significant_exposure": True, "category": "violence"},
                chat_type="group",
            ),
        ],
        gold=GOLD,
    )
    assert report.candidates == []
    reasons = {evaluation_id: reason for evaluation_id, reason in report.rejections}
    assert "conflicting chat types" in reasons["eval-sec"]
    assert "conflicting chat types" in reasons["eval-exp"]


def test_investigation_conflicting_labels_same_guard_type_rejected() -> None:
    report = build_investigation_export_report(
        [
            investigation_review(
                evaluation_id="eval-a",
                verdict="analyzer_correct",
                analyzer_output={"parent_should_know": False},
            ),
            investigation_review(
                evaluation_id="eval-b",
                verdict="analyzer_correct",
                analyzer_output={"parent_should_know": True},
                reviewed_at="2026-12-14T11:00:00+00:00",
            ),
        ],
        gold=GOLD,
    )
    assert report.candidates == []
    reasons = {evaluation_id: reason for evaluation_id, reason in report.rejections}
    assert "conflicting security labels" in reasons["eval-b"]


def test_investigation_duplicate_labels_deduplicated() -> None:
    report = build_investigation_export_report(
        [
            investigation_review(evaluation_id="eval-a"),
            investigation_review(evaluation_id="eval-b"),
        ],
        gold=GOLD,
    )
    assert len(report.candidates) == 1
    reasons = {evaluation_id: reason for evaluation_id, reason in report.rejections}
    assert reasons["eval-b"] == "duplicate of an exported candidate"


def test_investigation_exposure_requires_group_chat() -> None:
    report = build_investigation_export_report(
        [
            investigation_review(
                guard_type="exposure",
                analyzer_output={"significant_exposure": True, "category": "bullying"},
                chat_type="private",
            )
        ],
        gold=GOLD,
    )
    assert report.candidates == []
    assert any("non-group chat" in reason for _, reason in report.rejections)


def test_investigation_existing_gold_conversation_becomes_merge_proposal() -> None:
    gold_case = GOLD.cases[0]
    messages = [
        {"id": f"m{index}", "sender": m.sender, "text": m.text}
        for index, m in enumerate(gold_case.messages)
    ]
    report = build_investigation_export_report(
        [investigation_review(messages=messages)], gold=GOLD
    )
    assert report.candidates == []
    assert len(report.merge_proposals) == 1
    assert report.merge_proposals[0]["existing_case_id"] == gold_case.case_id
    assert "add security expectation" in report.merge_proposals[0]["proposal"]


def test_investigation_empty_snapshot_rejected() -> None:
    review = InvestigationReview(
        evaluation_id="eval-empty",
        guard_type="security",
        verdict="analyzer_correct",
        reviewer_user_id="reviewer-1",
        reviewed_at="2026-12-14T10:00:00+00:00",
        explicit_ground_truth=None,
        analyzer_output={"parent_should_know": False},
        judge_result={},
        conversation_snapshot={"chat": {"type": "private"}, "messages": []},
    )
    report = build_investigation_export_report([review], gold=GOLD)
    assert report.candidates == []
    assert "empty conversation snapshot" in report.rejections[0][1]


# --- approved fragment assembly (investigation export) ---------------------


def investigation_fragment(
    *,
    fingerprint: str = "a" * 64,
    guard_type: str = "security",
    chat_type: str = "private",
    expectation: dict[str, Any] | None = None,
    case_id: str | None = None,
) -> dict[str, Any]:
    return {
        "fingerprint": fingerprint,
        "case_id": case_id or f"investigation_{fingerprint[:12]}",
        "title": "Investigation review (production, pseudonymized)",
        "family": "investigation_feedback",
        "chat_type": chat_type,
        "split": "candidate",
        "origin": "real_pseudonymized",
        "source": "guard-regression-candidates-service",
        "child_name": "Shay",
        "messages": [
            {"id": f"{fingerprint[:12]}-m0", "sender": "other", "text": "היי"},
            {"id": f"{fingerprint[:12]}-m1", "sender": "child", "text": "שלום"},
        ],
        "guard_type": guard_type,
        "expectation": expectation
        or {
            "accepted_parent_should_know": [False],
            "accepted_child_roles": None,
            "required_evidence_message_ids": [],
            "rationale": None,
        },
        "review": {
            "evaluation_id": "eval-1",
            "verdict": "analyzer_correct",
            "reviewer_user_id": "reviewer-1",
            "reviewed_at": "2026-12-14T10:00:00+00:00",
            "ground_truth_source": "analyzer",
        },
    }


def test_assemble_fragments_single_guard_type() -> None:
    cases, conflicts = assemble_investigation_fragments([investigation_fragment()])
    assert not conflicts
    assert len(cases) == 1
    case = cases[0].case
    assert case["checkpoints"][0]["security"] == {
        "accepted_parent_should_know": [False],
        "accepted_child_roles": None,
        "required_evidence_message_ids": [],
        "rationale": None,
    }
    assert "exposure" not in case["checkpoints"][0]


def test_assemble_fragments_merges_guard_types_into_one_case() -> None:
    exposure_expectation = {
        "accepted_significant_exposure": [True],
        "expected_category": "violence",
        "required_evidence_message_ids": [],
        "rationale": None,
    }
    cases, conflicts = assemble_investigation_fragments(
        [
            investigation_fragment(guard_type="security", chat_type="group"),
            investigation_fragment(
                guard_type="exposure",
                chat_type="group",
                expectation=exposure_expectation,
                case_id="investigation_group",
            ),
        ]
    )
    assert not conflicts
    assert len(cases) == 1
    checkpoint = cases[0].case["checkpoints"][0]
    assert "security" in checkpoint
    assert checkpoint["exposure"] == exposure_expectation
    annotations = cases[0].case["annotations"]["investigation_review"]
    assert set(annotations) == {"security", "exposure"}


def test_assemble_fragments_conflicting_chat_types_reported() -> None:
    cases, conflicts = assemble_investigation_fragments(
        [
            investigation_fragment(guard_type="security", chat_type="private"),
            investigation_fragment(
                guard_type="exposure",
                chat_type="group",
                case_id="investigation_group",
            ),
        ]
    )
    assert cases == []
    assert len(conflicts) == 2
    assert all("conflicting chat types" in reason for _, reason in conflicts)


def test_assemble_fragments_duplicate_guard_type_reported() -> None:
    other = investigation_fragment(
        guard_type="security",
        case_id="investigation_second",
        expectation={
            "accepted_parent_should_know": [True],
            "accepted_child_roles": None,
            "required_evidence_message_ids": [],
            "rationale": None,
        },
    )
    cases, conflicts = assemble_investigation_fragments(
        [investigation_fragment(), other]
    )
    # Conflicting labels for one (fingerprint, guard type): reported, and
    # the surviving labels never silently promote.
    assert cases == []
    assert any(
        "multiple approved security fragments" in reason for _, reason in conflicts
    )


def test_assemble_fragments_missing_fields_reported() -> None:
    cases, conflicts = assemble_investigation_fragments(
        [{"case_id": "broken"}, investigation_fragment()]
    )
    assert len(cases) == 1
    assert len(conflicts) == 1
    assert "missing a fingerprint" in conflicts[0][1]


# --- production snapshot format (natural names / context.chat_type) --------


def test_snapshot_chat_type_reads_both_format_generations() -> None:
    from echo_v2.services.guard_parent_feedback_review_payload import (
        snapshot_chat_type,
    )

    legacy = {"chat": {"type": "group"}, "messages": []}
    natural_names = {
        "context": {"chat_type": "group", "monitored_child": "Shay"},
        "messages": [],
    }
    assert snapshot_chat_type(legacy) == "group"
    assert snapshot_chat_type(natural_names) == "group"
    assert snapshot_chat_type({"messages": []}) is None


def test_investigation_export_supports_natural_names_snapshots() -> None:
    """Current production snapshots carry context.chat_type, not chat.type.

    The builder consumes the sanitized snapshot exactly as the service and
    the export script produce it (sanitization pseudonymizes natural-name
    senders); the chat type must be read from ``context.chat_type``.
    """
    from echo_v2.services.guard_parent_feedback_review_payload import (
        sanitize_conversation_snapshot,
    )

    review = InvestigationReview(
        evaluation_id="eval-nn",
        guard_type="exposure",
        verdict="analyzer_correct",
        reviewer_user_id="reviewer-1",
        reviewed_at="2026-12-14T10:00:00+00:00",
        explicit_ground_truth=None,
        analyzer_output={"significant_exposure": True, "category": "bullying"},
        judge_result={"verdict": "correct"},
        conversation_snapshot=sanitize_conversation_snapshot(
            {
                "context": {"chat_type": "group", "monitored_child": "Shay"},
                "window": {"start": "2026-12-14T00:00:00+00:00"},
                "messages": [
                    {
                        "id": "message-1",
                        "sender": "אמא של שי",
                        "text": "בוא הביתה",
                        "is_monitored_child": False,
                    },
                    {
                        "id": "message-2",
                        "sender": "שי",
                        "text": "עוד חמש דקות",
                        "is_monitored_child": True,
                    },
                ],
            }
        ),
    )
    report = build_investigation_export_report([review], gold=GOLD)
    assert len(report.candidates) == 1
    case = report.candidates[0].case
    # The chat type is read from context.chat_type; senders are
    # pseudonymized by the shared sanitization before reaching the builder.
    assert case["chat_type"] == "group"
    assert {message["sender"] for message in case["messages"]} == {"other", "child"}
    exposure = case["checkpoints"][0]["exposure"]
    assert exposure["accepted_significant_exposure"] == [True]
    assert exposure["expected_category"] == "bullying"
    validate_candidates_against_gold(report, gold=GOLD)


def test_investigation_identity_conflicts_shared_semantics() -> None:
    """One definition of identity conflicts for every consumer path."""
    base = {
        "verdict": "analyzer_correct",
        "reviewer_user_id": "reviewer-1",
        "reviewed_at": "2026-12-14T10:00:00+00:00",
        "explicit_ground_truth": None,
        "judge_result": {},
        "conversation_snapshot": {
            "chat": {"type": "group"},
            "messages": [{"id": "m1", "sender": "other", "text": "hi"}],
        },
    }
    agreeing = [
        InvestigationReview(
            evaluation_id="eval-a",
            guard_type="security",
            analyzer_output={"parent_should_know": True},
            **base,
        ),
        InvestigationReview(
            evaluation_id="eval-b",
            guard_type="security",
            analyzer_output={"parent_should_know": True},
            **base,
        ),
    ]
    assert investigation_identity_conflicts(agreeing) == set()
    conflicting = agreeing + [
        InvestigationReview(
            evaluation_id="eval-c",
            guard_type="security",
            analyzer_output={"parent_should_know": False},
            **base,
        )
    ]
    fingerprint = snapshot_content_fingerprint(base["conversation_snapshot"])
    assert investigation_identity_conflicts(conflicting) == {(fingerprint, "security")}
    # Different guard types on the same conversation never conflict.
    different_guard = [
        InvestigationReview(
            evaluation_id="eval-d",
            guard_type="exposure",
            analyzer_output={"significant_exposure": False},
            **base,
        )
    ]
    assert investigation_identity_conflicts(agreeing + different_guard) == set()
    # Rejections (no resolvable ground truth) never conflict.
    rejected = [
        InvestigationReview(
            evaluation_id="eval-e",
            guard_type="security",
            analyzer_output={"parent_should_know": True},
            **{**base, "verdict": "insufficient_information"},
        )
    ]
    assert investigation_identity_conflicts(rejected + agreeing) == set()


def test_assembled_cases_strip_production_identifiers() -> None:
    fragment = investigation_fragment()
    fragment["review"]["evaluation_id"] = "eval-1"
    fragment["review"]["reviewer_user_id"] = "reviewer-1"
    cases, conflicts = assemble_investigation_fragments([fragment])
    assert not conflicts
    annotation = cases[0].case["annotations"]["investigation_review"]["security"]
    assert set(annotation) == {"verdict", "reviewed_at", "ground_truth_source"}


# --- auxiliary-label contracts and cross-source merge semantics ------------


def test_explicit_ground_truth_supports_all_analyzer_category_contracts() -> None:
    from echo_v2.evals.feedback_candidates import _explicit_ground_truth

    security = _explicit_ground_truth(
        "security",
        {"decision": True, "category": "bullying", "child_role": "target"},
    )
    assert isinstance(security, ResolvedGroundTruth)
    assert (security.decision, security.category, security.child_role) == (
        True,
        "bullying",
        "target",
    )
    exposure = _explicit_ground_truth(
        "exposure", {"decision": True, "category": "sexual_harm"}
    )
    assert isinstance(exposure, ResolvedGroundTruth)
    assert exposure.category == "sexual_harm"
    newsletter = _explicit_ground_truth(
        "newsletter", {"decision": True, "category": "scam"}
    )
    assert isinstance(newsletter, ResolvedGroundTruth)
    assert newsletter.category == "scam"
    # Out-of-contract values are rejected, never silently dropped.
    for guard_type, payload in (
        ("security", {"decision": True, "category": "not_a_category"}),
        ("exposure", {"decision": True, "category": "scam"}),
        ("newsletter", {"decision": True, "category": "bullying"}),
        ("security", {"decision": True, "child_role": "not_a_role"}),
        ("newsletter", {"decision": True, "child_role": "target"}),
        ("exposure", {"decision": True, "child_role": "target"}),
        ("security", {"decision": False, "category": "bullying"}),
    ):
        rejected = _explicit_ground_truth(guard_type, payload)
        assert isinstance(rejected, InvestigationRejection), (guard_type, payload)


def test_endorsed_outputs_carry_categories_for_all_guard_types() -> None:
    analyzer = resolve_investigation_ground_truth(
        investigation_review(
            guard_type="security",
            analyzer_output={
                "parent_should_know": True,
                "category": "violence",
                "child_role": "participant",
            },
        )
    )
    assert isinstance(analyzer, ResolvedGroundTruth)
    assert (analyzer.category, analyzer.child_role) == ("violence", "participant")
    judge = resolve_investigation_ground_truth(
        investigation_review(
            guard_type="newsletter",
            verdict="judge_correct",
            analyzer_output={"parent_should_know": True, "category": "gambling"},
            judge_result={
                "verdict": "incorrect",
                "expected_correction": {
                    "decision": True,
                    "category": "scam",
                    "evidence_message_ids": [],
                },
            },
        )
    )
    assert isinstance(judge, ResolvedGroundTruth)
    assert judge.category == "scam"
    assert judge.source == "judge_correction"
    # Out-of-contract or negative-decision categories never become labels.
    dropped = resolve_investigation_ground_truth(
        investigation_review(
            guard_type="security",
            analyzer_output={"parent_should_know": True, "category": "scam"},
        )
    )
    assert isinstance(dropped, ResolvedGroundTruth)
    assert dropped.category is None


def test_resolve_representative_ground_truth_auxiliary_contracts() -> None:
    from echo_v2.evals.feedback_candidates import (
        resolve_representative_ground_truth,
        validate_representative_auxiliary_labels,
    )

    security = resolve_representative_ground_truth(
        "security", "true", {"category": "coercion", "child_role": "bystander"}
    )
    assert isinstance(security, ResolvedGroundTruth)
    assert (security.decision, security.category, security.child_role) == (
        True,
        "coercion",
        "bystander",
    )
    assert security.source == "representative"
    newsletter = resolve_representative_ground_truth(
        "newsletter", "true", {"category": "self_harm"}
    )
    assert isinstance(newsletter, ResolvedGroundTruth)
    assert newsletter.category == "self_harm"
    binary_only = resolve_representative_ground_truth("exposure", "false", None)
    assert isinstance(binary_only, ResolvedGroundTruth)
    assert (binary_only.decision, binary_only.category) == (False, None)
    for guard_type, label, auxiliary in (
        ("security", "true", {"category": "scam"}),
        ("exposure", "true", {"category": "gambling"}),
        ("newsletter", "true", {"category": "bullying"}),
        ("security", "false", {"category": "bullying"}),
        ("exposure", "true", {"child_role": "target"}),
        ("security", "true", {"child_role": "not_a_role"}),
        ("security", "insufficient_information", {"category": "bullying"}),
    ):
        rejected = resolve_representative_ground_truth(guard_type, label, auxiliary)
        assert isinstance(rejected, InvestigationRejection), (
            guard_type,
            label,
            auxiliary,
        )
    # The API validator mirrors the resolver; absent labels are valid.
    assert (
        validate_representative_auxiliary_labels("security", "true", None, None) is None
    )
    assert (
        validate_representative_auxiliary_labels(
            "security", "true", "bullying", "target"
        )
        is None
    )
    error = validate_representative_auxiliary_labels("exposure", "true", None, "target")
    assert error is not None and "child role" in error


def test_merge_ground_truths_missing_auxiliary_is_not_a_contradiction() -> None:
    from echo_v2.evals.feedback_candidates import merge_ground_truths

    representative = ResolvedGroundTruth(decision=True, source="representative")
    investigation = ResolvedGroundTruth(
        decision=True, category="bullying", child_role="target", source="explicit"
    )
    merged, provenance = merge_ground_truths([representative, investigation])
    assert isinstance(merged, ResolvedGroundTruth)
    assert (merged.decision, merged.category, merged.child_role) == (
        True,
        "bullying",
        "target",
    )
    assert provenance == {"category": "explicit", "child_role": "explicit"}
    # A single label keeps its own source and provenance.
    single, single_provenance = merge_ground_truths([investigation])
    assert single is investigation
    assert single_provenance == {
        "category": "explicit",
        "child_role": "explicit",
    }


def test_merge_ground_truths_rejects_explicit_conflicts() -> None:
    from echo_v2.evals.feedback_candidates import merge_ground_truths

    decision_conflict, _ = merge_ground_truths(
        [
            ResolvedGroundTruth(decision=True, source="representative"),
            ResolvedGroundTruth(decision=False, source="explicit"),
        ]
    )
    assert isinstance(decision_conflict, InvestigationRejection)
    assert "conflicting decisions" in decision_conflict.reason
    category_conflict, _ = merge_ground_truths(
        [
            ResolvedGroundTruth(decision=True, category="bullying"),
            ResolvedGroundTruth(decision=True, category="violence"),
        ]
    )
    assert isinstance(category_conflict, InvestigationRejection)
    assert "conflicting category" in category_conflict.reason
    role_conflict, _ = merge_ground_truths(
        [
            ResolvedGroundTruth(decision=True, child_role="target"),
            ResolvedGroundTruth(decision=True, child_role="bystander"),
        ]
    )
    assert isinstance(role_conflict, InvestigationRejection)
    assert "conflicting child_role" in role_conflict.reason


def test_identity_conflicts_use_merge_semantics() -> None:
    snapshot = {"chat": {"type": "private"}, "messages": snapshot_messages()}
    compatible = [
        investigation_review(
            evaluation_id="eval-a",
            verdict="both_incorrect",
            explicit_ground_truth={"decision": True, "category": "bullying"},
            messages=snapshot["messages"],
        ),
    ]
    # A representative true (decision-only) on the same conversation is a
    # compatible enrichment, not a conflict — handled via merge_ground_truths
    # over both sources in the service; here the pure investigation side
    # stays non-conflicting for the enriched pair.
    assert investigation_identity_conflicts(compatible) == set()
    conflicting = [
        investigation_review(
            evaluation_id="eval-b",
            verdict="both_incorrect",
            explicit_ground_truth={"decision": True, "category": "bullying"},
            messages=snapshot["messages"],
        ),
        investigation_review(
            evaluation_id="eval-c",
            verdict="both_incorrect",
            explicit_ground_truth={"decision": True, "category": "violence"},
            messages=snapshot["messages"],
        ),
    ]
    conflicts = investigation_identity_conflicts(conflicting)
    assert len(conflicts) == 1


def test_investigation_expectation_carries_categories() -> None:
    security = investigation_expectation(
        "security",
        ResolvedGroundTruth(decision=True, category="coercion", child_role="target"),
    )
    assert security["accepted_categories"] == ["coercion"]
    assert security["accepted_child_roles"] == ["target"]
    newsletter = investigation_expectation(
        "newsletter", ResolvedGroundTruth(decision=True, category="scam")
    )
    assert newsletter["accepted_categories"] == ["scam"]
    decision_only = investigation_expectation(
        "newsletter", ResolvedGroundTruth(decision=False)
    )
    assert decision_only["accepted_categories"] is None
