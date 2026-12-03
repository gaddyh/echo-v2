"""Contract tests for content hashing and sync change detection.

Content hashes must derive from the actual example inputs, reference
outputs and immutable identity metadata — never from case IDs or
analyzer context hashes alone. Stable example identities stay separate
from content hashes.
"""

from __future__ import annotations

from uuid import NAMESPACE_URL, uuid5

from langsmith import schemas

from echo_v2.evals.dataset_sync import plan_sync
from echo_v2.evals.examples import (
    example_content_hash,
    with_content_hash,
)
from tests.evaluation.guard.eval_support import (
    EvalOptions,
    judge_case_from_example,
    judge_example,
    load_judge_examples,
    matcher_examples,
)
from tests.evaluation.guard.guard_judge_eval_cases import (
    generate_security_judge_cases,
)

DATASET = "echo-guard-security"


def _example(
    key: str,
    *,
    inputs: dict | None = None,
    outputs: dict | None = None,
    content_hash: str | None = "hash-1",
    human_reviewed: bool = False,
) -> schemas.Example:
    metadata: dict = {
        "example_key": key,
        "case_id": key.split(":")[1],
        "split": "dev",
        "origin": "synthetic",
    }
    if content_hash:
        metadata["content_hash"] = content_hash
    if human_reviewed:
        metadata["human_reviewed"] = True
    return schemas.Example(
        id=uuid5(NAMESPACE_URL, f"echo-guard:{DATASET}:{key}"),
        inputs=inputs or {"conversation": {"messages": [{"id": "m1"}]}},
        outputs=outputs or {"expected_parent_should_know": [False]},
        metadata=metadata,
    )


def test_hash_changes_when_expected_output_changes() -> None:
    base = _example("security:case_a:m1")
    changed = with_content_hash(
        _example("security:case_a:m1", outputs={"expected_parent_should_know": [True]})
    )
    assert (changed.metadata or {})["content_hash"] != (base.metadata or {})[
        "content_hash"
    ]


def test_hash_changes_when_conversation_content_changes() -> None:
    first = with_content_hash(_example("security:case_a:m1"))
    second = with_content_hash(
        _example(
            "security:case_a:m1",
            inputs={
                "conversation": {
                    "messages": [{"id": "m1", "sender": "other", "text": "different"}]
                }
            },
        )
    )
    assert (first.metadata or {})["content_hash"] != (second.metadata or {})[
        "content_hash"
    ]


def test_hash_changes_when_analyzer_output_or_policy_changes() -> None:
    # Judge example inputs embed the analyzer output and policy, so
    # both feed the hash through the inputs.
    cases = generate_security_judge_cases()
    first = judge_example("security", cases[0])
    second = judge_example(
        "security",
        cases[0].__class__(
            **{
                **vars(cases[0]),
                "analyzer_output": {
                    **cases[0].analyzer_output,
                    "parent_should_know": not cases[0].analyzer_output.get(
                        "parent_should_know"
                    ),
                },
            }
        ),
    )
    assert (first.metadata or {})["content_hash"] != (second.metadata or {})[
        "content_hash"
    ]
    third = judge_example(
        "security",
        cases[0].__class__(
            **{**vars(cases[0]), "analyzer_policy": "a different policy"}
        ),
    )
    assert (first.metadata or {})["content_hash"] != (third.metadata or {})[
        "content_hash"
    ]


def test_hash_is_deterministic_and_ignores_volatile_metadata() -> None:
    inputs = {"conversation": {"messages": [{"id": "m1"}]}}
    outputs = {"expected_parent_should_know": [False]}
    first = example_content_hash(
        inputs=inputs, outputs=outputs, metadata={"example_key": "k", "notes": "v1"}
    )
    second = example_content_hash(
        inputs=inputs, outputs=outputs, metadata={"example_key": "k", "notes": "v2"}
    )
    assert first == second


def test_stable_identity_is_independent_of_content_hash() -> None:
    first = _example("security:case_a:m1", content_hash="hash-1")
    second = _example("security:case_a:m1", content_hash="hash-2")
    assert first.id == second.id


def test_sync_detects_expected_output_change_as_update() -> None:
    local = [
        with_content_hash(
            _example(
                "security:case_a:m1", outputs={"expected_parent_should_know": [True]}
            )
        )
    ]
    remote = [with_content_hash(_example("security:case_a:m1"))]
    report = plan_sync(local, remote, dataset_name=DATASET)
    assert report.counts == {"update": 1}


def test_sync_conflicts_on_human_reviewed_content_change() -> None:
    local = [
        with_content_hash(
            _example(
                "security:case_a:m1", outputs={"expected_parent_should_know": [True]}
            )
        )
    ]
    remote = [with_content_hash(_example("security:case_a:m1", human_reviewed=True))]
    report = plan_sync(local, remote, dataset_name=DATASET)
    assert report.counts == {"conflict": 1}


def test_judge_examples_use_real_content_hashes() -> None:
    cases = generate_security_judge_cases()
    example = judge_example("security", cases[0])
    expected = example_content_hash(
        inputs=example.inputs,
        outputs=example.outputs,
        metadata=example.metadata,
    )
    assert (example.metadata or {})["content_hash"] == expected
    # The hash must NOT be the analyzer context hash (serialized input
    # alone) — expected outputs participate too.
    assert (example.metadata or {})["content_hash"] != cases[0].context_hash


def test_judge_example_round_trip_through_case_view() -> None:
    cases = generate_security_judge_cases()
    example = judge_example("security", cases[0])
    view = judge_case_from_example(example)
    assert view.case_key == cases[0].case_key
    assert view.expected_verdict == cases[0].expected_verdict
    assert view.expected_failure_categories == cases[0].expected_failure_categories


def test_matcher_examples_use_real_content_hashes() -> None:
    examples = matcher_examples()
    for example in examples:
        expected = example_content_hash(
            inputs=example.inputs,
            outputs=example.outputs,
            metadata=example.metadata,
        )
        assert (example.metadata or {})["content_hash"] == expected


def test_local_judge_examples_carry_content_hashes() -> None:
    examples = load_judge_examples("security", EvalOptions(source="local"))
    assert examples
    assert all(
        isinstance((example.metadata or {}).get("content_hash"), str)
        and len((example.metadata or {})["content_hash"]) == 64
        for example in examples
    )
