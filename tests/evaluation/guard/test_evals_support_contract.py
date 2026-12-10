"""Validation-failure and metadata coverage for the evals package.

These tests pin the error branches of the canonical loader/validator
and the experiment metadata helpers so bad Gold data fails loudly with
actionable messages.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from echo_v2.evals.canonical import (
    CanonicalCase,
    CanonicalCheckpoint,
    CanonicalGoldDataset,
    ExposureExpectation,
    SecurityExpectation,
    dump_canonical_gold,
    load_canonical_gold,
    validate_canonical_dataset,
)
from echo_v2.evals.examples import ExampleFilter, build_examples
from echo_v2.evals.experiment_metadata import (
    collect_experiment_metadata,
    git_commit,
    git_dirty,
    prompt_hash,
)
from tests.evaluation.guard.eval_support import dump_results_json, load_gold


def _case(
    **overrides: object,
) -> CanonicalCase:
    from echo_v2.domain.guard_simple import SimpleConversationMessage

    defaults: dict[str, object] = {
        "case_id": "c1",
        "title": "t",
        "family": "f",
        "chat_type": "group",
        "split": "dev",
        "origin": "synthetic",
        "source": "test",
        "child_name": "Shay",
        "messages": (
            SimpleConversationMessage("m1", "other", "hello"),
            SimpleConversationMessage("m2", "child", "hi"),
        ),
        "checkpoints": (
            CanonicalCheckpoint(
                "m2",
                security=SecurityExpectation(accepted_parent_should_know=(False,)),
            ),
        ),
    }
    defaults.update(overrides)
    return CanonicalCase(**defaults)  # type: ignore[arg-type]


def _dataset(*cases: CanonicalCase) -> CanonicalGoldDataset:
    return CanonicalGoldDataset(schema_version="guard-canonical-v1", cases=cases)


def _valid_dataset() -> CanonicalGoldDataset:
    exposure_case = _case(
        case_id="c2",
        checkpoints=(
            CanonicalCheckpoint(
                "m2",
                exposure=ExposureExpectation(accepted_significant_exposure=(True,)),
            ),
        ),
    )
    return _dataset(_case(), exposure_case)


def test_valid_dataset_passes() -> None:
    validate_canonical_dataset(_valid_dataset())


def test_wrong_schema_version_is_rejected() -> None:
    with pytest.raises(ValueError, match="unsupported schema version"):
        validate_canonical_dataset(
            CanonicalGoldDataset(schema_version="other", cases=())
        )


def test_empty_dataset_is_rejected() -> None:
    with pytest.raises(ValueError, match="no cases"):
        validate_canonical_dataset(
            CanonicalGoldDataset(schema_version="guard-canonical-v1", cases=())
        )


@pytest.mark.parametrize(
    ("field", "value", "match"),
    [
        ("chat_type", "solo", "invalid chat_type"),
        ("split", "prod", "invalid split"),
        ("origin", "mystery", "invalid origin"),
        ("child_name", "", "child_name"),
    ],
)
def test_invalid_case_fields_are_rejected(
    field: str, value: object, match: str
) -> None:
    with pytest.raises(ValueError, match=match):
        validate_canonical_dataset(_dataset(_case(**{field: value})))


def test_duplicate_case_ids_are_rejected() -> None:
    with pytest.raises(ValueError, match="duplicate case_id"):
        validate_canonical_dataset(_dataset(_case(), _case()))


def test_unknown_checkpoint_message_is_rejected() -> None:
    with pytest.raises(ValueError, match="unknown checkpoint message"):
        validate_canonical_dataset(
            _dataset(
                _case(
                    checkpoints=(
                        CanonicalCheckpoint(
                            "m99",
                            security=SecurityExpectation(
                                accepted_parent_should_know=(False,)
                            ),
                        ),
                    )
                )
            )
        )


def test_non_chronological_checkpoints_are_rejected() -> None:
    from echo_v2.domain.guard_simple import SimpleConversationMessage

    messages = (
        SimpleConversationMessage("m1", "other", "a"),
        SimpleConversationMessage("m2", "child", "b"),
    )
    with pytest.raises(ValueError, match="chronological"):
        validate_canonical_dataset(
            _dataset(
                _case(
                    messages=messages,
                    checkpoints=(
                        CanonicalCheckpoint(
                            "m2",
                            security=SecurityExpectation(
                                accepted_parent_should_know=(False,)
                            ),
                        ),
                        CanonicalCheckpoint(
                            "m1",
                            security=SecurityExpectation(
                                accepted_parent_should_know=(False,)
                            ),
                        ),
                    ),
                )
            )
        )


def test_future_evidence_is_rejected() -> None:
    with pytest.raises(ValueError, match="after the checkpoint"):
        validate_canonical_dataset(
            _dataset(
                _case(
                    checkpoints=(
                        CanonicalCheckpoint(
                            "m1",
                            security=SecurityExpectation(
                                accepted_parent_should_know=(True,),
                                required_evidence_message_ids=("m2",),
                            ),
                        ),
                    )
                )
            )
        )


def test_duplicate_evidence_ids_are_rejected() -> None:
    with pytest.raises(ValueError, match="evidence IDs must be unique"):
        validate_canonical_dataset(
            _dataset(
                _case(
                    checkpoints=(
                        CanonicalCheckpoint(
                            "m2",
                            exposure=ExposureExpectation(
                                accepted_significant_exposure=(True,),
                                required_evidence_message_ids=("m1", "m1"),
                            ),
                        ),
                    )
                )
            )
        )


def test_exposure_on_private_chat_is_rejected() -> None:
    with pytest.raises(ValueError, match="group chat"):
        validate_canonical_dataset(
            _dataset(
                _case(
                    chat_type="private",
                    checkpoints=(
                        CanonicalCheckpoint(
                            "m2",
                            exposure=ExposureExpectation(
                                accepted_significant_exposure=(True,)
                            ),
                        ),
                    ),
                )
            )
        )


def test_empty_security_label_is_rejected() -> None:
    with pytest.raises(ValueError, match="security label must not be empty"):
        validate_canonical_dataset(
            _dataset(
                _case(
                    checkpoints=(
                        CanonicalCheckpoint(
                            "m2",
                            security=SecurityExpectation(
                                accepted_parent_should_know=()
                            ),
                        ),
                    )
                )
            )
        )


def test_empty_child_roles_are_rejected() -> None:
    from echo_v2.domain.guard_simple import ChildRole

    with pytest.raises(ValueError, match="accepted_child_roles must not be empty"):
        validate_canonical_dataset(
            _dataset(
                _case(
                    checkpoints=(
                        CanonicalCheckpoint(
                            "m2",
                            security=SecurityExpectation(
                                accepted_parent_should_know=(False,),
                                accepted_child_roles=(),
                            ),
                        ),
                    )
                )
            )
        )
    assert ChildRole.PARTICIPANT.value == "participant"


def test_dataset_without_exposure_labels_is_rejected() -> None:
    with pytest.raises(ValueError, match="no exposure labels"):
        validate_canonical_dataset(_dataset(_case()))


def test_missing_message_or_checkpoint_lists_are_rejected() -> None:
    with pytest.raises(ValueError, match="no messages"):
        validate_canonical_dataset(_dataset(_case(messages=())))
    with pytest.raises(ValueError, match="no checkpoints"):
        validate_canonical_dataset(_dataset(_case(checkpoints=())))


def test_duplicate_message_ids_are_rejected() -> None:
    from echo_v2.domain.guard_simple import SimpleConversationMessage

    with pytest.raises(ValueError, match="message IDs must be unique"):
        validate_canonical_dataset(
            _dataset(
                _case(
                    messages=(
                        SimpleConversationMessage("m1", "other", "a"),
                        SimpleConversationMessage("m1", "child", "b"),
                    ),
                    checkpoints=(
                        CanonicalCheckpoint(
                            "m1",
                            security=SecurityExpectation(
                                accepted_parent_should_know=(False,)
                            ),
                        ),
                    ),
                )
            )
        )


def test_dump_and_reload_round_trip(tmp_path: Path) -> None:
    dataset = _valid_dataset()
    path = tmp_path / "gold.json"
    dump_canonical_gold(dataset, path)
    reloaded = load_canonical_gold(path)
    assert reloaded.case_ids == dataset.case_ids


@pytest.mark.parametrize(
    ("mutation", "match"),
    [
        ({"schema_version": "nope"}, "unsupported schema_version"),
        ({"cases": []}, "cases array"),
        ({"cases": [{"case_id": "x"}]}, "messages must be a non-empty array"),
    ],
)
def test_loader_rejects_bad_payloads(
    tmp_path: Path, mutation: dict, match: str
) -> None:
    payload: dict = {
        "schema_version": "guard-canonical-v1",
        "cases": [{}],
    }
    payload.update(mutation)
    if mutation.get("cases") == [{}]:
        payload["cases"] = [{"case_id": "x"}]
    path = tmp_path / "bad.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises((ValueError, TypeError), match=match):
        load_canonical_gold(path)


def test_loader_rejects_non_object_payload(tmp_path: Path) -> None:
    path = tmp_path / "bad.json"
    path.write_text("[]", encoding="utf-8")
    with pytest.raises(TypeError, match="JSON object"):
        load_canonical_gold(path)


def test_loader_rejects_unknown_case_keys(tmp_path: Path) -> None:
    dataset = _valid_dataset()
    path = tmp_path / "gold.json"
    dump_canonical_gold(dataset, path)
    payload = json.loads(path.read_text())
    payload["cases"][0]["surprise"] = 1
    path.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(ValueError, match="unknown case keys"):
        load_canonical_gold(path)


def test_checkpoint_lookup_and_missing(tmp_path: Path) -> None:
    dataset = _valid_dataset()
    case = dataset.case("c1")
    assert case.checkpoint("m2").after_message_id == "m2"
    with pytest.raises(KeyError):
        case.checkpoint("m404")
    with pytest.raises(KeyError):
        dataset.case("c404")


def test_example_filter_rejects_bad_limit() -> None:
    with pytest.raises(ValueError, match="limit must be positive"):
        ExampleFilter(limit=0)


def test_build_examples_rejects_unknown_analyzer() -> None:
    with pytest.raises(ValueError, match="unknown analyzer"):
        build_examples(load_gold(), analyzer="judgeling")


def test_build_examples_requires_a_match() -> None:
    with pytest.raises(ValueError, match="no examples matched"):
        build_examples(load_gold(), analyzer="security", family="no-such-family")


def test_git_metadata_helpers() -> None:
    assert git_commit() is None or len(git_commit()) == 40
    assert isinstance(git_dirty(), bool)
    assert prompt_hash("x") == prompt_hash("x")
    assert prompt_hash("x") != prompt_hash("y")


def test_collect_experiment_metadata_records_all_fields() -> None:
    metadata = collect_experiment_metadata(
        component="security-analyzer",
        model="gpt-test",
        dataset_name="echo-guard-security",
        dataset_version="v1",
        dataset_split="dev",
        provider="openai",
        reasoning_effort="medium",
        analyzer_version="a1",
        prompt_version="p1",
        prompt_hash_value="h1",
        repetitions=3,
        dataset_source="local",
        extra={"custom": "value"},
    )
    assert metadata["component"] == "security-analyzer"
    assert metadata["model"] == "gpt-test"
    assert metadata["dataset_name"] == "echo-guard-security"
    assert metadata["dataset_version"] == "v1"
    assert metadata["dataset_split"] == "dev"
    assert metadata["provider"] == "openai"
    assert metadata["reasoning_effort"] == "medium"
    assert metadata["analyzer_version"] == "a1"
    assert metadata["prompt_version"] == "p1"
    assert metadata["prompt_hash"] == "h1"
    assert metadata["repetitions"] == 3
    assert metadata["dataset_source"] == "local"
    assert metadata["git_commit"] is None or len(metadata["git_commit"]) == 40
    assert isinstance(metadata["git_dirty"], bool)
    assert metadata["evaluation_contract_version"]
    assert metadata["custom"] == "value"


class _FakeResults:
    """Minimal async-iterable experiment-results stand-in."""

    def __init__(self, rows: list[dict[str, object]]) -> None:
        self._rows = rows

    def __aiter__(self) -> _FakeResults:
        return self

    async def __anext__(self) -> dict[str, object]:
        if not self._rows:
            raise StopAsyncIteration
        return self._rows.pop(0)


def _result_row(
    *,
    case_id: str,
    decision: object,
    summary: str = "conversation-derived text",
) -> dict[str, object]:
    return {
        "example": {
            "metadata": {
                "example_key": f"security:{case_id}:m1",
                "case_id": case_id,
                "checkpoint_id": "m1",
                "origin": "synthetic",
            },
            "outputs": {"expected_parent_should_know": [decision]},
        },
        "run": {
            "outputs": {
                "parent_should_know": decision,
                "evidence_message_ids": ["m1"],
                "summary": summary,
                "reason": summary,
                "error": None,
            }
        },
        "evaluation_results": {"results": [{"key": "full_contract", "score": 1}]},
    }


@pytest.mark.asyncio
async def test_dump_results_json_handles_pydantic_style_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    target = tmp_path / "results.json"
    monkeypatch.setenv("GUARD_EVAL_RESULTS_JSON", str(target))
    row = SimpleNamespace(
        example=SimpleNamespace(
            metadata={
                "example_key": "security:case_p:m1",
                "case_id": "case_p",
                "checkpoint_id": "m1",
            },
            outputs={"expected_parent_should_know": [False]},
        ),
        run=SimpleNamespace(
            outputs={
                "parent_should_know": False,
                "evidence_message_ids": [],
                "summary": "s",
            }
        ),
        evaluation_results=SimpleNamespace(
            results=[SimpleNamespace(key="full_contract", score=0)]
        ),
    )

    await dump_results_json(
        _FakeResults([row]),  # type: ignore[arg-type]
        component="security",
    )

    payload = json.loads(target.read_text(encoding="utf-8"))
    dumped = payload["security"][0]
    assert dumped["case_id"] == "case_p"
    assert dumped["gold"] == {"expected_parent_should_know": [False]}
    assert dumped["output"]["parent_should_know"] is False
    assert "summary" not in dumped["output"]
    assert dumped["scores"] == {"full_contract": 0}


@pytest.mark.asyncio
async def test_dump_results_json_records_rows_without_free_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "results.json"
    monkeypatch.setenv("GUARD_EVAL_RESULTS_JSON", str(target))
    results = _FakeResults(
        [_result_row(case_id="case_a", decision=True, summary="name quotes")]
    )

    await dump_results_json(results, component="security")

    payload = json.loads(target.read_text(encoding="utf-8"))
    row = payload["security"][0]
    assert row["case_id"] == "case_a"
    assert row["checkpoint_id"] == "m1"
    assert row["origin"] == "synthetic"
    assert row["gold"] == {"expected_parent_should_know": [True]}
    assert row["output"]["parent_should_know"] is True
    assert row["output"]["evidence_message_ids"] == ["m1"]
    assert "summary" not in row["output"]
    assert "reason" not in row["output"]
    assert "summary" not in str(row)
    assert row["scores"] == {"full_contract": 1}


@pytest.mark.asyncio
async def test_dump_results_json_replaces_component_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "results.json"
    monkeypatch.setenv("GUARD_EVAL_RESULTS_JSON", str(target))
    await dump_results_json(
        _FakeResults([_result_row(case_id="case_a", decision=True)]),
        component="security",
    )
    await dump_results_json(
        _FakeResults([_result_row(case_id="case_b", decision=False)]),
        component="exposure",
    )

    payload = json.loads(target.read_text(encoding="utf-8"))
    assert [row["case_id"] for row in payload["security"]] == ["case_a"]
    assert [row["case_id"] for row in payload["exposure"]] == ["case_b"]

    await dump_results_json(
        _FakeResults([_result_row(case_id="case_c", decision=False)]),
        component="security",
    )
    payload = json.loads(target.read_text(encoding="utf-8"))
    assert [row["case_id"] for row in payload["security"]] == ["case_c"]
    assert [row["case_id"] for row in payload["exposure"]] == ["case_b"]


@pytest.mark.asyncio
async def test_dump_results_json_is_noop_without_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("GUARD_EVAL_RESULTS_JSON", raising=False)
    results = _FakeResults([_result_row(case_id="case_a", decision=True)])

    await dump_results_json(results, component="security")

    assert not list(tmp_path.iterdir())


@pytest.mark.asyncio
async def test_dump_results_json_survives_corrupt_existing_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "results.json"
    target.write_text("not json", encoding="utf-8")
    monkeypatch.setenv("GUARD_EVAL_RESULTS_JSON", str(target))

    await dump_results_json(
        _FakeResults([_result_row(case_id="case_a", decision=True)]),
        component="security",
    )

    payload = json.loads(target.read_text(encoding="utf-8"))
    assert [row["case_id"] for row in payload["security"]] == ["case_a"]
