"""Offline contract tests: remote (LangSmith) dataset sourcing for all five runners.

These prove that ``GUARD_EVAL_SOURCE=langsmith`` actually reads the
corresponding remote dataset (with frozen-version and split selection),
that reference outputs come from the remote examples — so editing an
expected output in LangSmith changes the next evaluation — and that
runners never claim a remote dataset version while evaluating local
examples.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest
from langsmith import schemas

from echo_v2.domain.guard_simple import SimpleConversation, SimpleConversationMessage
from echo_v2.evals.evaluators import security_evaluator
from tests.evaluation.guard.eval_support import (
    EvalOptions,
    dataset_version_for_metadata,
    eval_request_timeout_seconds,
    judge_case_from_example,
    legacy_judge_request,
    load_examples,
    load_judge_examples,
    load_matcher_examples,
    matcher_examples,
    override_judge_payload_order,
    override_payload_order,
    summary_metrics_for,
    upload_results_for,
)


def _remote_example(
    *,
    case_id: str = "case_a",
    outputs: dict | None = None,
    example_key: str = "security:case_a:m1",
) -> schemas.Example:
    return schemas.Example(
        id=uuid4(),
        inputs={
            "conversation": {"messages": [{"id": "m1", "sender": "other", "text": "x"}]}
        },
        outputs=outputs
        or {
            "expected_parent_should_know": [False],
            "required_evidence_message_ids": [],
        },
        metadata={
            "example_key": example_key,
            "case_id": case_id,
            "family": "f",
            "schema_version": "guard-canonical-v1",
        },
    )


class FakeRemoteClient:
    """Records list_examples calls and returns canned remote examples."""

    def __init__(self, examples: list[schemas.Example]) -> None:
        self.examples = examples
        self.calls: list[dict[str, Any]] = []

    def list_examples(self, **kwargs: Any) -> list[schemas.Example]:
        self.calls.append(kwargs)
        return list(self.examples)


def _remote_options(**overrides: Any) -> EvalOptions:
    defaults: dict[str, Any] = {
        "source": "langsmith",
        "dataset_version": "2026-12-03T00:00:00+00:00",
        "split": "dev",
    }
    defaults.update(overrides)
    return EvalOptions(**defaults)


def test_security_remote_source_reads_the_remote_dataset() -> None:
    client = FakeRemoteClient([_remote_example()])
    examples = load_examples("security", _remote_options(), client=client)
    assert len(examples) == 1
    assert (examples[0].outputs or {}).get("expected_parent_should_know") == [False]
    assert client.calls == [
        {
            "dataset_name": "echo-guard-security",
            "as_of": "2026-12-03T00:00:00+00:00",
            "splits": ["dev"],
        }
    ]


def test_exposure_remote_source_reads_the_remote_dataset() -> None:
    example = _remote_example(
        outputs={"expected_significant_exposure": [None]},
        example_key="exposure:case_a:m1",
    )
    client = FakeRemoteClient([example])
    examples = load_examples("exposure", _remote_options(), client=client)
    assert len(examples) == 1
    assert client.calls[0]["dataset_name"] == "echo-guard-exposure"


def test_judge_remote_source_reads_the_remote_dataset() -> None:
    example = _remote_example(
        outputs={
            "expected_verdict": "incorrect",
            "expected_failure_categories": ["potential_false_positive"],
        },
        example_key="judge:security:case_a:m1:incorrect_decision_true",
    )
    example = example.model_copy(
        update={
            "inputs": {
                "serialized_input": "{}",
                "analyzer_output": {"parent_should_know": True},
                "analyzer_model": "m",
                "analyzer_prompt_version": "p",
                "analyzer_version": "a",
                "analyzer_policy": "policy",
                "context_hash": "h",
            },
            "metadata": {
                **(example.metadata or {}),
                "guard_type": "security",
                "case_id": "case_a",
                "checkpoint_id": "m1",
                "variant": "incorrect_decision_true",
                "variant_group": "decision_error",
            },
        }
    )
    client = FakeRemoteClient([example])
    examples = load_judge_examples("security", _remote_options(), client=client)
    assert len(examples) == 1
    assert client.calls[0]["dataset_name"] == "echo-guard-security-judge"
    # The summary case view uses the REMOTE reference outputs, not
    # locally regenerated expectations.
    case = judge_case_from_example(examples[0])
    assert case.expected_verdict == "incorrect"
    assert case.expected_failure_categories == ("potential_false_positive",)


def test_matcher_remote_source_reads_the_remote_dataset() -> None:
    example = _remote_example(
        outputs={"expected_decision": "same_incident", "expected_incident_id": "a1"},
        example_key="matcher:case_a:a2",
    )
    client = FakeRemoteClient([example])
    examples = load_matcher_examples(_remote_options(), client=client)
    assert len(examples) == 1
    assert client.calls[0]["dataset_name"] == "echo-guard-incident-matcher"


def test_judge_remote_source_never_generates_local_expectations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _boom(**kwargs: object) -> None:
        raise AssertionError("local judge generation must not run in remote mode")

    monkeypatch.setattr(
        "tests.evaluation.guard.guard_judge_eval_cases.generate_judge_cases", _boom
    )
    client = FakeRemoteClient(
        [
            _remote_example(
                outputs={"expected_verdict": "correct"},
                example_key="judge:security:case_a:m1:v",
            )
        ]
    )
    examples = load_judge_examples("security", _remote_options(), client=client)
    assert len(examples) == 1


def test_matcher_remote_source_never_generates_local_expectations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _boom(**kwargs: object) -> None:
        raise AssertionError("local matcher generation must not run in remote mode")

    monkeypatch.setattr("tests.evaluation.guard.eval_support.matcher_examples", _boom)
    client = FakeRemoteClient(
        [_remote_example(outputs={"expected_decision": "new_incident"})]
    )
    examples = load_matcher_examples(_remote_options(), client=client)
    assert len(examples) == 1


def test_editing_a_remote_expectation_changes_the_evaluation() -> None:
    example = _remote_example(
        outputs={
            "expected_parent_should_know": [True],
            "required_evidence_message_ids": [],
        },
    )

    run = SimpleNamespace(
        outputs={
            "parent_should_know": True,
            "child_role": "target",
            "evidence_message_ids": ["m1"],
        },
        error=None,
    )

    scores = {
        result.key: result.score
        for result in security_evaluator(run, example)["results"]
    }
    assert scores["decision_correct"] is True
    # An expectation edited directly in LangSmith flips the result
    # without any repository change.
    edited = example.model_copy(
        update={"outputs": {"expected_parent_should_know": [False]}}
    )
    scores = {
        result.key: result.score
        for result in security_evaluator(run, edited)["results"]
    }
    assert scores["decision_correct"] is False
    assert scores["full_contract"] is False


def test_local_evaluation_never_claims_a_remote_dataset_version() -> None:
    local = EvalOptions(source="local", dataset_version="v9")
    assert dataset_version_for_metadata(local) is None
    remote = EvalOptions(source="langsmith", dataset_version="v9")
    assert dataset_version_for_metadata(remote) == "v9"


def test_upload_results_disabled_for_restricted_local_runs() -> None:
    restricted_local = EvalOptions(source="local", include_real=True)
    assert upload_results_for(restricted_local) is False
    normal_local = EvalOptions(source="local", include_real=False)
    assert upload_results_for(normal_local) is True
    remote = EvalOptions(source="langsmith", include_real=True)
    assert upload_results_for(remote) is True


def test_upload_results_can_be_disabled_for_offline_local_runs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    local = EvalOptions(source="local")
    monkeypatch.setenv("GUARD_EVAL_UPLOAD_RESULTS", "0")
    assert upload_results_for(local) is False
    monkeypatch.setenv("GUARD_EVAL_UPLOAD_RESULTS", "1")
    assert upload_results_for(local) is True


def test_offline_override_cannot_enable_restricted_local_uploads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GUARD_EVAL_UPLOAD_RESULTS", "1")
    assert upload_results_for(EvalOptions(source="local", include_real=True)) is False


def test_eval_request_timeout_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GUARD_EVAL_REQUEST_TIMEOUT_SECONDS", raising=False)
    assert eval_request_timeout_seconds() == 60
    monkeypatch.setenv("GUARD_EVAL_REQUEST_TIMEOUT_SECONDS", "30")
    assert eval_request_timeout_seconds() == 30
    monkeypatch.setenv("GUARD_EVAL_REQUEST_TIMEOUT_SECONDS", "301")
    with pytest.raises(ValueError, match="between 1 and 300"):
        eval_request_timeout_seconds()


@pytest.mark.parametrize("guard_type", ["security", "exposure"])
def test_legacy_payload_order_matches_the_pre_change_shape(
    monkeypatch: pytest.MonkeyPatch, guard_type: str
) -> None:
    from importlib import import_module

    monkeypatch.setenv("GUARD_EVAL_INPUT_ORDER", "legacy")
    payload_order = override_payload_order(monkeypatch, guard_type)
    module_name = (
        "echo_v2.services.guard_simple_analyzer"
        if guard_type == "security"
        else "echo_v2.services.guard_exposure_analyzer"
    )
    module = import_module(module_name)
    conversation = SimpleConversation(
        child_user_id="child",
        child_name="Shay",
        chat_id="chat@g.us",
        chat_type="group",
        connection_id="connection",
        timezone="Asia/Jerusalem",
        window_start=datetime(2026, 12, 8, tzinfo=timezone.utc),
        window_end=datetime(2026, 12, 8, 1, tzinfo=timezone.utc),
        monitored_child_role="child",
        messages=(SimpleConversationMessage("m1", "other", "hello"),),
    )
    payload = json.loads(module._build_user_message(conversation))

    assert payload_order == "legacy"
    assert list(payload)[2] == "window"
    assert payload["window"]["timezone"] == "Asia/Jerusalem"
    assert list(payload)[3] == "messages"


def test_judge_request_order_override_uses_legacy_and_optimized_shapes() -> None:
    serialized_input = '{"chat":{"id":"c1"},"messages":[]}'
    analyzer_output = {"verdict": "correct", "details": {"full": True}}
    analyzer_policy = "complete static analyzer policy"
    legacy = legacy_judge_request(
        serialized_input=serialized_input,
        analyzer_output=analyzer_output,
        analyzer_policy=analyzer_policy,
    )
    optimized = json.dumps(
        {
            "production_analyzer_policy": analyzer_policy,
            "production_analyzer_input": serialized_input,
            "production_analyzer_output": analyzer_output,
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )

    assert list(json.loads(legacy)) == [
        "production_analyzer_input",
        "production_analyzer_output",
        "production_analyzer_policy",
    ]
    assert list(json.loads(optimized)) == [
        "production_analyzer_policy",
        "production_analyzer_input",
        "production_analyzer_output",
    ]
    assert json.loads(legacy) == json.loads(optimized)
    with override_judge_payload_order("legacy"):
        from echo_v2.services.guard_judge import _serialize_judge_request

        assert (
            _serialize_judge_request(
                serialized_input=serialized_input,
                analyzer_output=analyzer_output,
                analyzer_policy=analyzer_policy,
            )
            == legacy
        )
    with override_judge_payload_order("optimized"):
        from echo_v2.services.guard_judge import _serialize_judge_request

        assert (
            _serialize_judge_request(
                serialized_input=serialized_input,
                analyzer_output=analyzer_output,
                analyzer_policy=analyzer_policy,
            )
            == optimized
        )


def test_summary_metrics_are_read_from_offline_evaluation_results() -> None:
    result = SimpleNamespace(
        _summary_results={
            "results": [
                SimpleNamespace(
                    key="metrics",
                    value={"true_positives": 2, "false_negatives": 1},
                )
            ]
        }
    )
    assert summary_metrics_for(result) == {
        "true_positives": 2,
        "false_negatives": 1,
    }


def test_matcher_examples_gate_real_production_assessments() -> None:
    default = matcher_examples()
    assert all(
        (example.metadata or {}).get("origin") != "real_pseudonymized"
        for example in default
    )
    with_real = matcher_examples(include_restricted=True)
    restricted = [
        example
        for example in with_real
        if (example.metadata or {}).get("origin") == "real_pseudonymized"
    ]
    assert len(restricted) == 8
    assert len(with_real) - len(default) == 8
    assert all(
        (example.metadata or {}).get("case_id") == "mikush_pain_breathing"
        for example in restricted
    )


def test_judge_examples_preserve_source_provenance() -> None:
    options = EvalOptions(source="local", include_real=True)
    examples = load_judge_examples("security", options)
    origins = {(example.metadata or {}).get("origin") for example in examples}
    assert "real_pseudonymized" in origins
    assert "synthetic" in origins
    # Default generation excludes restricted-origin conversations.
    default = load_judge_examples("security", EvalOptions(source="local"))
    assert all(
        (example.metadata or {}).get("origin") != "real_pseudonymized"
        for example in default
    )
