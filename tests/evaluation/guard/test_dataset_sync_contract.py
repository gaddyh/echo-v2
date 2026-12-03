"""Deterministic contract tests for the LangSmith dataset sync utility."""

from __future__ import annotations

import json
from pathlib import Path
from uuid import NAMESPACE_URL, UUID, uuid5

import pytest
from langsmith import schemas

from echo_v2.evals.dataset_sync import (
    apply_sync,
    describe_workspace,
    export_frozen,
    plan_sync,
)

DATASET = "echo-guard-security"


def _example(
    key: str,
    *,
    content_hash: str = "hash-1",
    human_reviewed: bool = False,
    example_id: UUID | None = None,
    extra_metadata: dict | None = None,
) -> schemas.Example:
    metadata = {
        "example_key": key,
        "content_hash": content_hash,
        "case_id": key.split(":")[1],
        "split": "dev",
        "origin": "synthetic",
    }
    if human_reviewed:
        metadata["human_reviewed"] = True
    if extra_metadata:
        metadata.update(extra_metadata)
    return schemas.Example(
        id=example_id or uuid5(NAMESPACE_URL, f"echo-guard:{DATASET}:{key}"),
        inputs={"conversation": {"messages": [{"id": "m1"}]}},
        outputs={"expected_parent_should_know": [False]},
        metadata=metadata,
    )


class FakeWriter:
    def __init__(self) -> None:
        self.created_dataset = False
        self.created: list[schemas.ExampleCreate] = []
        self.updated: list[schemas.ExampleUpdate] = []

    def create_dataset(self, dataset_name: str, **kwargs) -> None:
        self.created_dataset = True

    def create_examples(self, *, dataset_name=None, examples=None, **kw) -> None:
        self.created.extend(examples or [])

    def update_examples(self, *, dataset_name=None, updates=None, **kw) -> None:
        self.updated.extend(updates or [])


class FakeDataset:
    def __init__(self, name: str, created_at: str = "2026-01-01") -> None:
        self.name = name
        self.created_at = created_at


class FakeExampleReader:
    def __init__(self, datasets, examples_by_name) -> None:
        self._datasets = datasets
        self._examples = examples_by_name

    def list_datasets(self, **kwargs):
        return iter(self._datasets)

    def list_examples(self, dataset_name=None, **kwargs):
        return iter(self._examples.get(dataset_name or "", []))

    def list_dataset_versions(self, **kwargs):
        from datetime import datetime

        class V:
            tags = ("v1",)
            as_of = datetime(2026, 1, 1)

        return iter([V()])


def test_first_sync_creates_everything() -> None:
    local = [_example("security:case_a:m1"), _example("security:case_b:m2")]
    report = plan_sync(local, [], dataset_name=DATASET)
    assert report.counts == {"create": 2}


def test_rerun_is_idempotent() -> None:
    local = [_example("security:case_a:m1"), _example("security:case_b:m2")]
    remote = [
        _example("security:case_a:m1"),
        _example("security:case_b:m2"),
    ]
    report = plan_sync(local, remote, dataset_name=DATASET)
    assert report.counts == {"unchanged": 2}


def test_changed_content_is_an_update() -> None:
    local = [_example("security:case_a:m1", content_hash="hash-2")]
    remote = [_example("security:case_a:m1", content_hash="hash-1")]
    report = plan_sync(local, remote, dataset_name=DATASET)
    assert report.counts == {"update": 1}
    assert "hash-1 -> hash-2" in report.actions[0].detail


def test_human_reviewed_examples_are_never_overwritten() -> None:
    local = [_example("security:case_a:m1", content_hash="hash-2")]
    remote = [
        _example("security:case_a:m1", content_hash="hash-1", human_reviewed=True)
    ]
    report = plan_sync(local, remote, dataset_name=DATASET)
    assert report.counts == {"conflict": 1}
    assert "human_reviewed" in report.actions[0].detail


def test_stable_example_ids() -> None:
    first = _example("security:case_a:m1")
    second = _example("security:case_a:m1")
    assert first.id == second.id
    other = _example("security:case_a:m2")
    assert first.id != other.id


def test_remote_id_mismatch_is_a_conflict() -> None:
    local = [_example("security:case_a:m1")]
    remote = [
        _example(
            "security:case_a:m1",
            example_id=uuid5(NAMESPACE_URL, "something-else"),
        )
    ]
    report = plan_sync(local, remote, dataset_name=DATASET)
    assert report.counts == {"conflict": 1}


def test_foreign_and_remote_only_examples_are_never_touched() -> None:
    local = [_example("security:case_a:m1")]
    foreign = schemas.Example(
        id=uuid5(NAMESPACE_URL, "foreign"),
        inputs={"x": 1},
        outputs=None,
        metadata={"manual": True},
    )
    remote_only = _example("security:case_z:m9")
    report = plan_sync(local, [foreign, remote_only], dataset_name=DATASET)
    counts = report.counts
    assert counts["foreign"] >= 2  # unkeyed + remote-only
    assert counts.get("create") == 1


def test_restricted_origins_are_skipped() -> None:
    local = [
        _example("security:case_a:m1"),
        _example(
            "security:case_b:m2",
            extra_metadata={"origin": "real_pseudonymized"},
        ),
    ]
    report = plan_sync(local, [], dataset_name=DATASET)
    assert report.counts == {"create": 1, "skipped": 1}
    assert report.actions[0].example_key == "security:case_a:m1"


def test_duplicate_local_keys_are_rejected() -> None:
    local = [_example("security:case_a:m1"), _example("security:case_a:m1")]
    with pytest.raises(ValueError, match="duplicate local example_key"):
        plan_sync(local, [], dataset_name=DATASET)


def test_apply_sync_dry_run_performs_no_writes() -> None:
    writer = FakeWriter()
    local = [_example("security:case_a:m1")]
    report = plan_sync(local, [], dataset_name=DATASET)
    apply_sync(writer, report, local, [], dry_run=True)
    assert not writer.created
    assert not writer.updated
    assert not writer.created_dataset


def test_apply_sync_creates_and_updates() -> None:
    writer = FakeWriter()
    local = [
        _example("security:case_a:m1"),
        _example("security:case_b:m2", content_hash="hash-2"),
    ]
    remote = [_example("security:case_b:m2", content_hash="hash-1")]
    report = plan_sync(local, remote, dataset_name=DATASET)
    apply_sync(writer, report, local, remote, dry_run=False, dataset_exists=True)
    assert not writer.created_dataset
    assert len(writer.created) == 1
    assert writer.created[0].id == local[0].id
    assert len(writer.updated) == 1
    assert writer.updated[0].id == local[1].id


def test_apply_sync_preserves_reviewer_metadata_on_update() -> None:
    writer = FakeWriter()
    local = [_example("security:case_b:m2", content_hash="hash-2")]
    remote = [
        _example(
            "security:case_b:m2",
            content_hash="hash-1",
            extra_metadata={"reviewer_tag": "keep-me"},
        )
    ]
    report = plan_sync(local, remote, dataset_name=DATASET)
    apply_sync(writer, report, local, remote, dry_run=False, dataset_exists=True)
    updated = writer.updated[0]
    assert updated.metadata is not None
    assert updated.metadata["reviewer_tag"] == "keep-me"
    assert updated.metadata["content_hash"] == "hash-2"


def test_describe_workspace_lists_only_guard_datasets() -> None:
    reader = FakeExampleReader(
        datasets=[
            FakeDataset("echo-guard-security"),
            FakeDataset("unrelated-dataset"),
        ],
        examples_by_name={"echo-guard-security": [_example("security:a:m1")]},
    )
    found = describe_workspace(reader)
    assert [d["dataset_name"] for d in found] == ["echo-guard-security"]
    assert found[0]["example_count"] == 1


def test_export_frozen_writes_payload(tmp_path: Path) -> None:
    reader = FakeExampleReader(
        datasets=[FakeDataset("echo-guard-security")],
        examples_by_name={"echo-guard-security": [_example("security:a:m1")]},
    )
    out = tmp_path / "frozen.json"
    payload = export_frozen(reader, "echo-guard-security", out, as_of="v1")
    assert payload["example_count"] == 1
    assert payload["dataset_name"] == "echo-guard-security"
    written = json.loads(out.read_text())
    assert written["examples"][0]["metadata"]["example_key"] == "security:a:m1"
    assert written["versions"][0]["tags"] == ["v1"]
