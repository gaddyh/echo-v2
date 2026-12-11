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
    QueueAnnotation,
    RepresentativeReview,
    build_export_report,
    build_representative_export_report,
    dump_proposal,
    fetch_completed_annotations,
    validate_candidates_against_gold,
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


# --- representative (stratified sampling) export — direct PostgreSQL source ---


def representative_snapshot(
    *,
    chat_type: str = "private",
    messages: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    return {
        "monitored_child": {"user_id": "hash", "name": "monitored-child"},
        "chat": {"type": chat_type, "id": "hash"},
        "window": {"start": "2026-12-10T06:00:00+00:00"},
        "messages": messages if messages is not None else snapshot_messages(),
    }


def representative_review(
    *,
    sample_id: str = "sample-1",
    guard_type: str = "security",
    label: str = "true",
    chat_type: str = "private",
    messages: list[dict[str, str]] | None = None,
) -> RepresentativeReview:
    return RepresentativeReview(
        sample_id=sample_id,
        guard_type=guard_type,
        label=label,
        conversation_snapshot=representative_snapshot(
            chat_type=chat_type, messages=messages
        ),
    )


def test_representative_security_candidate_is_decision_only_and_valid() -> None:
    report = build_representative_export_report(
        [representative_review(label="false")], gold=GOLD
    )
    assert len(report.candidates) == 1
    case = report.candidates[0].case
    assert case["case_id"].startswith("representative_")
    assert case["origin"] == "real_pseudonymized"
    assert case["split"] == "candidate"
    checkpoint = case["checkpoints"][0]["security"]
    assert checkpoint["accepted_parent_should_know"] == [False]
    # Decision-only Security candidates are structurally valid —
    # accepted_child_roles is optional in the canonical schema.
    assert checkpoint["accepted_child_roles"] is None
    validate_candidates_against_gold(report, gold=GOLD)


def test_representative_exposure_group_candidate_and_non_group_rejection() -> None:
    group = representative_review(
        sample_id="sample-exp",
        guard_type="exposure",
        label="true",
        chat_type="group",
    )
    private = representative_review(
        sample_id="sample-exp-private",
        guard_type="exposure",
        label="true",
        chat_type="private",
    )
    report = build_representative_export_report([group, private], gold=GOLD)
    assert len(report.candidates) == 1
    checkpoint = report.candidates[0].case["checkpoints"][0]["exposure"]
    assert checkpoint["accepted_significant_exposure"] == [True]
    reasons = [reason for _, reason in report.rejections]
    assert any("non-group chat" in reason for reason in reasons)
    validate_candidates_against_gold(report, gold=GOLD)


def test_representative_insufficient_information_never_becomes_gold() -> None:
    report = build_representative_export_report(
        [representative_review(label="insufficient_information")], gold=GOLD
    )
    assert report.candidates == []
    assert report.rejections[0][0] == "sample-1"
    assert "insufficient_information" in report.rejections[0][1]


def test_representative_duplicate_and_conflicting_labels() -> None:
    first = representative_review(sample_id="sample-a", label="true")
    same_label = representative_review(sample_id="sample-b", label="true")
    conflicting = representative_review(sample_id="sample-c", label="false")
    report = build_representative_export_report(
        [first, same_label, conflicting], gold=GOLD
    )
    assert len(report.candidates) == 1
    reasons = {sample_id: reason for sample_id, reason in report.rejections}
    assert reasons["sample-b"] == "duplicate of an exported candidate"
    assert "conflicting labels" in reasons["sample-c"]


def test_representative_existing_gold_conversation_becomes_merge_proposal() -> None:
    gold_case = GOLD.cases[0]
    messages = [
        {"id": f"m{index}", "sender": m.sender, "text": m.text}
        for index, m in enumerate(gold_case.messages)
    ]
    report = build_representative_export_report(
        [representative_review(messages=messages)], gold=GOLD
    )
    assert report.candidates == []
    assert len(report.merge_proposals) == 1
    assert report.merge_proposals[0]["existing_case_id"] == gold_case.case_id


def test_representative_empty_snapshot_rejected() -> None:
    review = RepresentativeReview(
        sample_id="sample-empty",
        guard_type="security",
        label="true",
        conversation_snapshot={"chat": {"type": "private"}, "messages": []},
    )
    report = build_representative_export_report([review], gold=GOLD)
    assert report.candidates == []
    assert "empty conversation snapshot" in report.rejections[0][1]
