"""Offline contract tests proving per-component runner isolation.

Each target factory invokes exactly one production component. These
tests patch the *other* components' constructors to raise, then run
the target with a fake, so any cross-invocation would fail loudly
without any network access.
"""

from __future__ import annotations

import pytest
from langsmith import schemas

from tests.evaluation.guard.eval_support import (
    load_gold,
    make_exposure_target,
    make_judge_target,
    make_matcher_target,
    make_newsletter_target,
    make_security_target,
)


def _forbid(monkeypatch: pytest.MonkeyPatch, module: str, cls: str) -> None:
    def _boom(*args: object, **kwargs: object) -> None:
        raise AssertionError(f"{cls} must not be constructed during this eval")

    monkeypatch.setattr(f"{module}.{cls}", _boom)


def _security_example() -> dict:
    dataset = load_gold()
    case = dataset.case("simple_meetup_benign")
    checkpoint = case.checkpoints[0]
    from echo_v2.evals.examples import security_example

    return security_example(case, checkpoint).inputs


def _exposure_example() -> dict:
    dataset = load_gold()
    case = dataset.case("bullying_other_child")
    checkpoint = case.checkpoints[-1]
    from echo_v2.evals.examples import exposure_example

    return exposure_example(case, checkpoint).inputs


def _newsletter_example() -> dict:
    dataset = load_gold()
    case = dataset.case("N04_memes_entertainment")
    checkpoint = case.checkpoints[-1]
    from echo_v2.evals.examples import newsletter_example

    return newsletter_example(case, checkpoint).inputs


class FakeAnalyzer:
    def __init__(self, output: dict) -> None:
        self._output = output
        self.calls = 0

    async def analyze_with_raw(self, conversation: object) -> object:
        self.calls += 1

        class _Run:
            assessment = type("A", (), self._output)()
            latency_ms = 1.0
            prompt_tokens = 1
            completion_tokens = 1
            total_tokens = 2

        return _Run()


class FakeJudge:
    async def evaluate(self, **kwargs: object) -> object:
        from echo_v2.domain.guard_judge_evaluation import (
            GuardJudgeEvaluation,
            GuardJudgeVerdict,
        )

        return GuardJudgeEvaluation(
            guard_type="security",
            verdict=GuardJudgeVerdict.CORRECT,
            score=1.0,
            failure_categories=(),
            explanation="ok",
            expected_correction=None,
            evidence_message_ids=(),
            model="fake",
            provider="openai",
            prompt_version="v1",
            assessment_id="a1",
        )


class FakeMatcher:
    async def match(self, **kwargs: object) -> object:
        from echo_v2.services.incident_matcher import IncidentMatchDecision

        class Result:
            decision = IncidentMatchDecision.NEW_INCIDENT
            incident_id = None
            reason = "fresh issue"

        return Result()


async def test_security_target_never_invokes_other_components(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _forbid(monkeypatch, "echo_v2.services.guard_exposure_analyzer", "ExposureAnalyzer")
    _forbid(
        monkeypatch, "echo_v2.services.guard_newsletter_analyzer", "NewsletterAnalyzer"
    )
    _forbid(monkeypatch, "echo_v2.services.guard_judge", "GuardJudge")
    _forbid(monkeypatch, "echo_v2.services.incident_matcher", "IncidentMatcher")
    analyzer = FakeAnalyzer(
        {
            "parent_should_know": False,
            "child_role": type("R", (), {"value": "bystander"})(),
            "category": None,
            "evidence_message_ids": (),
            "summary": "s",
            "reason": "r",
            "model": "m",
            "prompt_version": "v",
            "analyzer_version": "a",
        }
    )
    target = make_security_target(analyzer)
    outputs = await target(_security_example())
    assert outputs["error"] is None
    assert analyzer.calls == 1


async def test_exposure_target_never_invokes_other_components(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _forbid(
        monkeypatch, "echo_v2.services.guard_simple_analyzer", "SimpleSafetyAnalyzer"
    )
    _forbid(monkeypatch, "echo_v2.services.guard_judge", "GuardJudge")
    _forbid(monkeypatch, "echo_v2.services.incident_matcher", "IncidentMatcher")
    analyzer = FakeAnalyzer(
        {
            "significant_exposure": True,
            "category": type("C", (), {"value": "bullying"})(),
            "evidence_message_ids": ("m17",),
            "summary": "s",
            "reason": "r",
            "model": "m",
            "prompt_version": "v",
            "analyzer_version": "a",
        }
    )
    target = make_exposure_target(analyzer)
    outputs = await target(_exposure_example())
    assert outputs["error"] is None
    assert analyzer.calls == 1


async def test_newsletter_target_never_invokes_other_components(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _forbid(
        monkeypatch, "echo_v2.services.guard_simple_analyzer", "SimpleSafetyAnalyzer"
    )
    _forbid(monkeypatch, "echo_v2.services.guard_exposure_analyzer", "ExposureAnalyzer")
    _forbid(
        monkeypatch, "echo_v2.services.guard_newsletter_analyzer", "NewsletterAnalyzer"
    )
    _forbid(monkeypatch, "echo_v2.services.guard_judge", "GuardJudge")
    _forbid(monkeypatch, "echo_v2.services.incident_matcher", "IncidentMatcher")
    analyzer = FakeAnalyzer(
        {
            "parent_should_know": False,
            "category": None,
            "evidence_message_ids": (),
            "summary": "s",
            "reason": "r",
            "model": "m",
            "prompt_version": "v",
            "analyzer_version": "a",
        }
    )
    target = make_newsletter_target(analyzer)
    outputs = await target(_newsletter_example())
    assert outputs["error"] is None
    assert analyzer.calls == 1


async def test_judge_target_never_invokes_analyzers_or_matcher(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _forbid(
        monkeypatch, "echo_v2.services.guard_simple_analyzer", "SimpleSafetyAnalyzer"
    )
    _forbid(monkeypatch, "echo_v2.services.guard_exposure_analyzer", "ExposureAnalyzer")
    _forbid(monkeypatch, "echo_v2.services.incident_matcher", "IncidentMatcher")
    target = make_judge_target(FakeJudge(), policy_version="v1")
    outputs = await target(
        {
            "serialized_input": "{}",
            "analyzer_output": {"verdict": "correct"},
            "analyzer_model": "m",
            "analyzer_prompt_version": "p",
            "analyzer_version": "a",
            "analyzer_policy": "policy",
            "context_hash": "h",
        }
    )
    assert outputs["verdict"] == "correct"


async def test_matcher_target_never_invokes_analyzers_or_judges(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _forbid(
        monkeypatch, "echo_v2.services.guard_simple_analyzer", "SimpleSafetyAnalyzer"
    )
    _forbid(monkeypatch, "echo_v2.services.guard_exposure_analyzer", "ExposureAnalyzer")
    _forbid(monkeypatch, "echo_v2.services.guard_judge", "GuardJudge")
    target = make_matcher_target(FakeMatcher())
    outputs = await target(
        {
            "alert_type": "security",
            "assessment": {
                "summary": "s",
                "reason": "r",
                "evidence_message_ids": ["e1"],
                "created_at": "2026-01-01T00:00:00+00:00",
            },
            "candidates": [],
        }
    )
    assert outputs["decision"] == "new_incident"
    assert outputs["incident_id"] is None


def test_runner_files_carry_isolation_markers() -> None:
    expected = {
        "test_eval_security_analyzer.py": "eval_security",
        "test_eval_exposure_analyzer.py": "eval_exposure",
        "test_eval_newsletter_analyzer.py": "eval_newsletter",
        "test_eval_security_judge.py": "eval_security_judge",
        "test_eval_exposure_judge.py": "eval_exposure_judge",
        "test_eval_newsletter_judge.py": "eval_newsletter_judge",
        "test_eval_incident_matcher.py": "eval_incident_matcher",
    }
    from pathlib import Path

    directory = Path(__file__).resolve().parent
    for filename, marker in expected.items():
        text = (directory / filename).read_text()
        assert f"pytest.mark.{marker}" in text, filename
        assert "pytest.mark.eval_guard" in text, filename
        assert "OPENAI_API_KEY" in text, filename


def test_eval_support_options_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.evaluation.guard.eval_support import EvalOptions

    for name in (
        "GUARD_EVAL_CASE_IDS",
        "GUARD_EVAL_FAMILY",
        "GUARD_EVAL_SPLIT",
        "GUARD_EVAL_CASE_LIMIT",
        "GUARD_EVAL_REPETITIONS",
        "GUARD_EVAL_CONCURRENCY",
        "GUARD_EVAL_REPORT_ONLY",
        "GUARD_EVAL_SOURCE",
        "GUARD_EVAL_DATASET_VERSION",
        "GUARD_EVAL_INCLUDE_REAL",
    ):
        monkeypatch.delenv(name, raising=False)
    options = EvalOptions.from_env()
    assert options.source == "local"
    assert options.repetitions == 1
    assert options.report_only is False
    assert options.include_real is False
    assert options.case_ids == ()
    assert options.limit is None


def test_local_examples_never_touch_the_network() -> None:
    """Local mode must not construct a LangSmith client."""
    from tests.evaluation.guard.eval_support import EvalOptions, load_examples

    options = EvalOptions(source="local")
    examples = load_examples("security", options, client=None)
    assert examples
    assert all(isinstance(example, schemas.Example) for example in examples)
