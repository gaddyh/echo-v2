"""Branch coverage for evals-package error paths and helper utilities."""

from __future__ import annotations

import json
from types import SimpleNamespace
from uuid import uuid4

import pytest
from langsmith import schemas

from echo_v2.evals.canonical import (
    CanonicalCase,
    CanonicalCheckpoint,
    CanonicalGoldDataset,
    ExposureExpectation,
    SecurityExpectation,
    dump_canonical_gold,
    validate_canonical_dataset,
)

DATASET = "echo-guard-security"

from echo_v2.evals.dataset_sync import apply_sync, describe_workspace, plan_sync
from echo_v2.evals.evaluators import (
    exposure_summary_evaluator,
    incident_matcher_evaluator,
    security_evaluator,
)
from echo_v2.evals.examples import (
    ExampleFilter,
    build_examples,
    exposure_example,
    security_example,
    with_content_hash,
)
from echo_v2.evals.experiment_metadata import (
    collect_experiment_metadata,
    git_commit,
    git_dirty,
)
from tests.evaluation.guard.eval_support import load_gold


def _checkpoint_case(security: bool = True, exposure: bool = False) -> CanonicalCase:
    dataset = load_gold()
    case = dataset.case("simple_meetup_benign")
    checkpoint = case.checkpoints[0]
    return CanonicalCase(
        case_id=case.case_id,
        title=case.title,
        family=case.family,
        chat_type=case.chat_type,
        split=case.split,
        origin=case.origin,
        source=case.source,
        child_name=case.child_name,
        messages=case.messages,
        checkpoints=(
            CanonicalCheckpoint(
                after_message_id=checkpoint.after_message_id,
                security=checkpoint.security if security else None,
                exposure=None,
            ),
        ),
        annotations=case.annotations,
    )


def test_security_example_requires_a_security_label() -> None:
    case = _checkpoint_case(security=False)
    with pytest.raises(ValueError, match="no security label"):
        security_example(case, case.checkpoints[0])


def test_exposure_example_requires_an_exposure_label() -> None:
    case = _checkpoint_case()
    with pytest.raises(ValueError, match="no exposure label"):
        exposure_example(case, case.checkpoints[0])


def test_example_filter_family_and_split_mismatches() -> None:
    dataset = load_gold()
    case = dataset.case("simple_meetup_benign")
    strict = ExampleFilter(family="nope")
    assert not strict.matches(case)
    split = ExampleFilter(split="holdout")
    assert not split.matches(case)
    assert ExampleFilter().matches(case)


def test_example_filter_applies_limit() -> None:
    examples = [1, 2, 3]
    assert ExampleFilter(limit=2).apply_limit(examples) == [1, 2]
    assert ExampleFilter().apply_limit(examples) == [1, 2, 3]


def test_build_exposure_examples_returns_only_labeled_checkpoints() -> None:
    examples = build_examples(load_gold(), analyzer="exposure")
    assert examples
    assert all(
        "expected_significant_exposure" in (example.outputs or {})
        for example in examples
    )


def _run(outputs: object) -> SimpleNamespace:
    return SimpleNamespace(outputs=outputs)


def _example(outputs: dict) -> schemas.Example:
    return schemas.Example(
        id=uuid4(),
        inputs={"conversation": {"messages": [{"id": "m1"}]}},
        outputs=outputs,
        metadata={"example_key": "k"},
    )


def test_evaluators_handle_missing_and_non_dict_outputs() -> None:
    example = _example({"expected_parent_should_know": [False]})
    scores = {
        result.key: result.score
        for result in security_evaluator(
            _run(None),
            example,  # type: ignore[arg-type]
        )["results"]
    }
    assert scores["decision_correct"] is False
    bad = {
        result.key: result.score
        for result in security_evaluator(
            _run("oops"),
            example,  # type: ignore[arg-type]
        )["results"]
    }
    assert bad["full_contract"] is False


def test_evaluators_tolerate_missing_gold_keys() -> None:
    example = _example({})
    scores = {
        result.key: result.score
        for result in security_evaluator(_run({"parent_should_know": False}), example)[
            "results"
        ]
    }
    # Unlabeled expectations are never negative examples: no gold means
    # decision correctness cannot be established and fails closed.
    assert scores["decision_correct"] is False


def test_incident_matcher_evaluator_reference_branches() -> None:
    same_unspecified = _example({"expected_decision": "same_incident"})
    scores = {
        result.key: result.score
        for result in incident_matcher_evaluator(
            _run({"decision": "same_incident", "incident_id": "x"}),
            same_unspecified,
        )["results"]
    }
    assert scores["incident_ref_correct"] is True
    missing = {
        result.key: result.score
        for result in incident_matcher_evaluator(
            _run({"decision": "same_incident", "incident_id": None}),
            same_unspecified,
        )["results"]
    }
    assert missing["incident_ref_correct"] is False


def test_exposure_summary_evaluator_reports_metrics() -> None:
    example = _example({"expected_significant_exposure": [None]})
    runs = [_run({"significant_exposure": None})]
    summary = exposure_summary_evaluator(runs, [example])
    metrics = summary["results"][0]
    assert metrics.key == "metrics"
    assert metrics.value["uncertainty_accuracy"] == 1.0


def test_plan_sync_rejects_local_example_without_key() -> None:
    keyless = schemas.Example(
        id=uuid4(),
        inputs={"x": 1},
        outputs=None,
        metadata={"case_id": "a"},
    )
    with pytest.raises(TypeError, match="metadata.example_key"):
        plan_sync([keyless], [], dataset_name="echo-guard-security")


def test_apply_sync_creates_missing_dataset() -> None:
    from uuid import NAMESPACE_URL, uuid5

    class Writer:
        def __init__(self) -> None:
            self.created_dataset = False
            self.created: list = []
            self.updated: list = []

        def create_dataset(self, dataset_name: str, **kwargs: object) -> None:
            self.created_dataset = True

        def create_examples(self, *, dataset_name=None, examples=None, **kw) -> None:
            self.created.extend(examples or [])

        def update_examples(self, *, dataset_name=None, updates=None, **kw) -> None:
            self.updated.extend(updates or [])

    key = "security:case_a:m1"
    local = schemas.Example(
        id=uuid5(NAMESPACE_URL, f"echo-guard:echo-guard-security:{key}"),
        inputs={"conversation": {}},
        outputs={"expected_parent_should_know": [False]},
        metadata={
            "example_key": key,
            "content_hash": "h1",
            "case_id": "case_a",
            "split": "dev",
            "origin": "synthetic",
        },
    )
    writer = Writer()
    report = plan_sync([local], [], dataset_name="echo-guard-security")
    apply_sync(writer, report, [local], [], dry_run=False, dataset_exists=False)
    assert writer.created_dataset
    assert len(writer.created) == 1
    rendered = report.render()
    assert "create" in rendered
    assert "counts" in rendered
    assert "security:case_a:m1" in rendered


def test_bad_message_and_checkpoint_payloads(tmp_path: object) -> None:
    from pathlib import Path

    from echo_v2.evals.canonical import load_canonical_gold

    base = {
        "schema_version": "guard-canonical-v1",
        "cases": [
            {
                "case_id": "c",
                "title": "t",
                "family": "f",
                "chat_type": "group",
                "split": "dev",
                "origin": "synthetic",
                "source": "s",
                "child_name": "Shay",
                "messages": [{"id": "m1", "sender": "other", "text": "x"}],
                "checkpoints": [
                    {
                        "after_message_id": "m1",
                        "security": {"accepted_parent_should_know": [False]},
                        "exposure": {"accepted_significant_exposure": [False]},
                    }
                ],
            }
        ],
    }

    def write(payload: dict, name: str) -> Path:
        path = Path(str(tmp_path)) / name
        path.write_text(json.dumps(payload), encoding="utf-8")
        return path

    def mutate(name: str, fn) -> Path:
        payload = json.loads(json.dumps(base))
        fn(payload)
        return write(payload, name)

    bad_cases: list[tuple[Path, str]] = [
        (
            mutate("a", lambda p: p.__setitem__("cases", ["x"])),
            "each case must be an object",
        ),
        (
            mutate("b", lambda p: p["cases"][0].__setitem__("checkpoints", [])),
            "checkpoints must be a non-empty array",
        ),
        (
            mutate("c", lambda p: p["cases"][0].__setitem__("messages", ["x"])),
            "each message must be an object",
        ),
        (
            mutate("d", lambda p: p["cases"][0]["messages"][0].__setitem__("zz", 1)),
            "unknown message keys",
        ),
        (
            mutate("e", lambda p: p["cases"][0]["checkpoints"][0].__setitem__("zz", 1)),
            "unknown checkpoint keys",
        ),
        (
            mutate(
                "f",
                lambda p: p["cases"][0]["checkpoints"][0].__setitem__("security", "x"),
            ),
            "security expectation must be an object",
        ),
        (
            mutate(
                "g",
                lambda p: p["cases"][0]["checkpoints"][0].__setitem__("exposure", "x"),
            ),
            "exposure expectation must be an object",
        ),
        (
            mutate(
                "h",
                lambda p: p["cases"][0]["checkpoints"][0]["security"].__setitem__(
                    "accepted_parent_should_know", []
                ),
            ),
            "accepted decisions must be a non-empty array",
        ),
        (
            mutate(
                "i",
                lambda p: p["cases"][0]["checkpoints"][0]["security"].__setitem__(
                    "accepted_parent_should_know", ["maybe"]
                ),
            ),
            "invalid decision label",
        ),
        (
            mutate(
                "j",
                lambda p: p["cases"][0]["checkpoints"][0]["security"].__setitem__(
                    "required_evidence_message_ids", "m1"
                ),
            ),
            "evidence IDs must be an array",
        ),
        (
            mutate("k", lambda p: p["cases"][0].__setitem__("title", "")),
            "must be a non-empty string",
        ),
        (
            mutate("l", lambda p: p["cases"][0].__setitem__("messages", [])),
            "messages must be a non-empty array",
        ),
    ]
    for path, match in bad_cases:
        with pytest.raises((ValueError, TypeError), match=match):
            load_canonical_gold(path)

    timestamped = json.loads(json.dumps(base))
    timestamped["cases"][0]["messages"][0]["timestamp"] = "2026-01-01T00:00:00+00:00"
    timestamped["cases"][0]["checkpoints"][0]["annotations"] = {"note": 1}
    loaded = load_canonical_gold(write(timestamped, "m"))
    assert loaded.cases[0].messages[0].timestamp is not None
    assert loaded.cases[0].checkpoints[0].annotations == {"note": 1}


def test_checkpoint_prefix_unknown_message_raises() -> None:
    from echo_v2.evals.canonical import checkpoint_prefix

    dataset = load_gold()
    case = dataset.case("simple_meetup_benign")
    with pytest.raises(KeyError, match="unknown checkpoint message"):
        checkpoint_prefix(case, "m999")


def test_dump_serializes_message_metadata_and_annotations(tmp_path: object) -> None:
    from datetime import datetime, timezone
    from pathlib import Path

    from echo_v2.domain.guard_simple import SimpleConversationMessage
    from echo_v2.evals.canonical import load_canonical_gold

    dataset = _checkpoint_case()
    message = SimpleConversationMessage(
        id="m1",
        sender="other",
        text="x",
        timestamp=datetime(2026, 1, 1, tzinfo=timezone.utc),
        enrichment_status="failed",
    )
    case = CanonicalCase(
        case_id=dataset.case_id,
        title=dataset.title,
        family=dataset.family,
        chat_type=dataset.chat_type,
        split=dataset.split,
        origin=dataset.origin,
        source=dataset.source,
        child_name=dataset.child_name,
        messages=(message,),
        checkpoints=(
            CanonicalCheckpoint(
                "m1",
                security=dataset.checkpoints[0].security,
                annotations={"note": "reviewed"},
            ),
        ),
    )
    wrapped = CanonicalGoldDataset(
        schema_version="guard-canonical-v1",
        cases=(case, _exposure_only_case()),
    )
    path = Path(str(tmp_path)) / "rich.json"
    dump_canonical_gold(wrapped, path)
    reloaded = load_canonical_gold(path)
    loaded = reloaded.cases[0]
    assert loaded.messages[0].timestamp is not None
    assert loaded.messages[0].enrichment_status == "failed"
    assert loaded.checkpoints[0].annotations == {"note": "reviewed"}
    payload = json.loads(path.read_text())
    assert payload["cases"][0]["messages"][0]["timestamp"]
    assert payload["cases"][0]["messages"][0]["enrichment_status"] == "failed"
    assert payload["cases"][0]["checkpoints"][0]["annotations"] == {"note": "reviewed"}


def _exposure_only_case() -> CanonicalCase:
    dataset = load_gold()
    case = dataset.case("bullying_other_child")
    return CanonicalCase(
        case_id=case.case_id,
        title=case.title,
        family=case.family,
        chat_type=case.chat_type,
        split=case.split,
        origin=case.origin,
        source=case.source,
        child_name=case.child_name,
        messages=case.messages,
        checkpoints=case.checkpoints,
        annotations=case.annotations,
    )


def test_validator_rejects_invalid_expectation_values() -> None:
    from types import SimpleNamespace

    bogus_role = SimpleNamespace(value="not_a_role")
    bad_cases = [
        _bad_case(
            "c1",
            CanonicalCheckpoint(
                "LAST",
                security=SecurityExpectation(accepted_parent_should_know=("maybe",)),
            ),
        ),
        _bad_case(
            "c2",
            CanonicalCheckpoint(
                "LAST",
                security=SecurityExpectation(
                    accepted_parent_should_know=(False,),
                    accepted_child_roles=(bogus_role,),
                ),
            ),
        ),
        _bad_case(
            "c3",
            CanonicalCheckpoint(
                "LAST",
                exposure=ExposureExpectation(accepted_significant_exposure=()),
            ),
            source="bullying_other_child",
        ),
        _bad_case(
            "c4",
            CanonicalCheckpoint(
                "LAST",
                exposure=ExposureExpectation(accepted_significant_exposure=("maybe",)),
            ),
            source="bullying_other_child",
        ),
        _bad_case(
            "c5",
            CanonicalCheckpoint(
                "LAST",
                exposure=ExposureExpectation(
                    accepted_significant_exposure=(True,),
                    expected_category="   ",
                ),
            ),
            source="bullying_other_child",
        ),
    ]
    matches = [
        "invalid security decision label",
        "unknown child role",
        "exposure label must not be empty",
        "invalid exposure decision label",
        "expected_category must be non-empty",
    ]
    for case, match in zip(bad_cases, matches, strict=True):
        with pytest.raises(ValueError, match=match):
            validate_canonical_dataset(
                CanonicalGoldDataset(schema_version="guard-canonical-v1", cases=(case,))
            )


def _case_kwargs(case_id: str, source: str = "simple_meetup_benign") -> dict:
    dataset = load_gold()
    case = dataset.case(source)
    kwargs = {
        "case_id": case_id,
        "title": case.title,
        "family": case.family,
        "chat_type": case.chat_type,
        "split": case.split,
        "origin": case.origin,
        "source": case.source,
        "child_name": case.child_name,
        "messages": case.messages,
    }
    kwargs["last_message_id"] = case.messages[-1].id
    return kwargs


def _bad_case(
    case_id: str,
    checkpoint: CanonicalCheckpoint,
    source: str = "simple_meetup_benign",
) -> CanonicalCase:
    kwargs = _case_kwargs(case_id, source)
    last = kwargs.pop("last_message_id")
    if checkpoint.after_message_id == "LAST":
        checkpoint = CanonicalCheckpoint(
            last,
            security=checkpoint.security,
            exposure=checkpoint.exposure,
            annotations=checkpoint.annotations,
        )
    return CanonicalCase(checkpoints=(checkpoint,), **kwargs)


def test_loader_rejects_non_object_checkpoint(tmp_path: object) -> None:
    from pathlib import Path

    from echo_v2.evals.canonical import load_canonical_gold

    path = Path(str(tmp_path)) / "bad.json"
    path.write_text(
        json.dumps(
            {
                "schema_version": "guard-canonical-v1",
                "cases": [
                    {
                        "case_id": "c",
                        "title": "t",
                        "family": "f",
                        "chat_type": "group",
                        "split": "dev",
                        "origin": "synthetic",
                        "source": "s",
                        "child_name": "Shay",
                        "messages": [{"id": "m1", "sender": "other", "text": "x"}],
                        "checkpoints": ["not-an-object"],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(TypeError, match="each checkpoint must be an object"):
        load_canonical_gold(path)


def test_sync_render_skips_unchanged_actions() -> None:
    key = "security:case_a:m1"
    local = [with_content_hash(_sync_example(key))]
    remote = [with_content_hash(_sync_example(key))]
    report = plan_sync(local, remote, dataset_name=DATASET)
    assert report.counts == {"unchanged": 1}
    rendered = report.render()
    assert key not in rendered
    # Only the header and counts lines remain — no per-action rows.
    assert len(rendered.splitlines()) == 2


def _sync_example(key: str) -> object:
    from uuid import NAMESPACE_URL, uuid5

    return schemas.Example(
        id=uuid5(NAMESPACE_URL, f"echo-guard:{DATASET}:{key}"),
        inputs={"conversation": {"messages": [{"id": "m1"}]}},
        outputs={"expected_parent_should_know": [False]},
        metadata={
            "example_key": key,
            "case_id": key.split(":")[1],
            "split": "dev",
            "origin": "synthetic",
        },
    )


def test_sync_skips_examples_with_unknown_origin() -> None:
    key = "security:case_unknown:m1"
    local = [
        with_content_hash(
            _sync_example(key).model_copy(
                update={
                    "metadata": {
                        "example_key": key,
                        "case_id": "case_unknown",
                        "split": "dev",
                        "origin": "mystery-origin",
                    }
                }
            )
        )
    ]
    report = plan_sync(local, [], dataset_name=DATASET)
    assert report.counts == {"skipped": 1}
    assert "unknown origin" in report.actions[0].detail


def test_example_filter_case_ids_mismatch() -> None:
    dataset = load_gold()
    case = dataset.case("simple_meetup_benign")
    filtered = ExampleFilter(case_ids=("other_case",))
    assert not filtered.matches(case)
    assert ExampleFilter(case_ids=("simple_meetup_benign",)).matches(case)


def test_git_helpers_return_none_on_subprocess_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import subprocess

    def _boom(*args: object, **kwargs: object) -> object:
        raise subprocess.TimeoutExpired(cmd="git", timeout=1)

    monkeypatch.setattr("echo_v2.evals.experiment_metadata.subprocess.run", _boom)
    assert git_commit() is None
    assert git_dirty() is False


def test_collect_experiment_metadata_without_extra() -> None:
    metadata = collect_experiment_metadata(component="c", model="m", dataset_name="d")
    assert "custom" not in metadata
    assert metadata["component"] == "c"


def test_describe_workspace_handles_unnamed_and_multiple_datasets() -> None:
    class NoNameDataset:
        name = None
        created_at = "2026-01-01"

    class GuardDataset:
        def __init__(self, name: str) -> None:
            self.name = name
            self.created_at = "2026-01-01"

    reader = _ReaderWithDatasets([NoNameDataset(), GuardDataset("echo-guard-security")])
    found = describe_workspace(reader)
    assert [d["dataset_name"] for d in found] == ["echo-guard-security"]


class _ReaderWithDatasets:
    def __init__(self, datasets: list) -> None:
        self._datasets = datasets

    def list_datasets(self, **kwargs):
        return iter(self._datasets)

    def list_examples(self, dataset_name=None, **kwargs):
        return iter([with_content_hash(_sync_example("security:a:m1"))])

    def list_dataset_versions(self, **kwargs):
        return iter([])
