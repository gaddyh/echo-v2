"""Cognitive Guard Analyzer adapter tests — mocked providers, no network.

Covers the pinned ``guardmyteen_ai`` runtime through Echo's adapter:
installation/import, the ready positive/negative contracts (private and
group), exact output-schema compatibility, Hebrew parent-message
compliance, evidence validation, the valid-but-unresolved
``requires_review`` outcome (persisted for human review, never a
negative), the technical-failure statuses (unresolved / partial_alert /
invalid_draft), timeouts, call-budget exhaustion, provider failures,
usage-ledger recording, and the shadow-evaluation surface. No real
conversation data.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import pytest
import tomllib
from guardmyteen_ai.cognitive import (
    COGNITIVE_VERSION,
    CognitiveAnalyzer,
    EchoDecision,
    prompt_hashes,
)
from guardmyteen_ai.providers.openai import Completion, ProviderError

from echo_v2.services.guard_cognitive_analyzer import (
    COGNITIVE_GUARD_ANALYZER_VERSION,
    COGNITIVE_GUARD_PROMPT_VERSION,
    COGNITIVE_PACKAGE_REVISION,
    CognitiveAnalysisError,
    GuardCognitiveAnalyzer,
    ShadowCognitiveAnalyzer,
)
from echo_v2.services.guard_universal_analyzer import (
    UNIVERSAL_GUARD_SCHEMA_SHA256,
    AnalyzerReviewRequired,
    UniversalAnalysisRun,
    UniversalGuardOutput,
)
from echo_v2.services.guard_universal_payload import UniversalInput

HEBREW = re.compile(r"[\u0590-\u05FF]")
VALID_DRAFT = "כדאי לשוחח ברוגע ולוודא שהיא מרגישה בטוחה."


# --- Fixtures -------------------------------------------------------------


def make_cognitive_input(
    *, chat_type: str = "private", previous: int = 1, latest: int = 2
) -> UniversalInput:
    """A valid Echo UniversalInput envelope (the package's exact contract)."""
    child = "Noa"
    previous_messages = [
        {
            "id": f"M{i}",
            "date": "2026-12-20",
            "time": "17:50",
            "sender": "P1",
            "text": f"Earlier context {i}",
        }
        for i in range(1, previous + 1)
    ]
    latest_messages: list[dict[str, Any]] = [
        {
            "id": f"M{previous + 1}",
            "date": "2026-12-20",
            "time": "18:00",
            "sender": f"{child} (monitored child)",
            "text": "אני מפוחדת ממה שקורה פה",
        }
    ]
    latest_messages += [
        {
            "id": f"M{previous + 1 + i}",
            "date": "2026-12-20",
            "time": "18:01",
            "sender": "P1",
            "text": f"Latest message {i}",
        }
        for i in range(1, latest)
    ]
    payload = {
        "context": {
            "chat_type": chat_type,
            "chat_name": None if chat_type == "private" else "הכיתה",
            "monitored_child_name": child,
            "local_datetime": "2026-12-20T18:00:00",
        },
        "previous_messages": previous_messages,
        "latest_messages": latest_messages,
    }
    total = previous + latest
    return UniversalInput(
        serialized=json.dumps(payload, ensure_ascii=False),
        child_user_id="child",
        chat_id="chat@c.us" if chat_type == "private" else "group@g.us",
        chat_type=chat_type,
        previous_message_ids=tuple(f"uuid-{i}" for i in range(1, previous + 1)),
        latest_message_ids=tuple(f"uuid-{i}" for i in range(previous + 1, total + 1)),
        short_to_id={f"M{i}": f"uuid-{i}" for i in range(1, total + 1)},
        id_to_short={f"uuid-{i}": f"M{i}" for i in range(1, total + 1)},
        local_datetime="2026-12-20T18:00:00",
    )


class FakeProvider:
    """Drives the real package CognitiveAnalyzer through every stage.

    Stage responses adapt to the exact input envelope, so any valid Echo
    UniversalInput flows end-to-end (mirrors the package's own mocked
    integration tests).
    """

    def __init__(
        self,
        *,
        severity: str | None = "high",
        likelihood: str = "evident",
        fail: str | None = None,
        draft: str = VALID_DRAFT,
    ) -> None:
        self.severity = severity
        self.likelihood = likelihood
        self.fail = fail
        self.draft = draft
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def complete_structured(
        self, *, prompt: str, data: str, decision_type: Any, schema_name: str
    ) -> Completion[Any]:
        self.calls.append((schema_name, json.loads(data)))
        if self.fail == schema_name:
            raise ProviderError("Mock failure")
        parsed: dict[str, Any] = json.loads(data)
        convo = parsed.get("conversation", parsed)
        latest_ids = parsed.get("mapped_latest_ids") or [
            m["id"] for m in convo.get("latest_messages", [])
        ]
        first_latest = latest_ids[0] if latest_ids else "M1"
        if schema_name == "situation_discovery":
            result: dict[str, Any] = {
                "situations": [{"id": "S1", "description": "Synthetic focal event"}]
            }
        elif schema_name == "message_mapping":
            result = {
                "mappings": [
                    {"message_id": mid, "situation_ids": ["S1"]} for mid in latest_ids
                ]
            }
        elif schema_name == "previous_mapping":
            situation_ids = [s["id"] for s in parsed["situations"]]
            result = {
                "mappings": [
                    {
                        "message_id": m["id"],
                        "situation_ids": situation_ids,
                    }
                    for m in convo.get("previous_messages", [])
                ]
            }
        elif schema_name == "dual_identity":
            result = {
                "conversation_role": ["recipient"],
                "event_role": ["target"],
                "conversation_reason": "Mock",
                "event_reason": "Mock",
                "conversation_evidence_message_ids": [first_latest],
                "event_evidence_message_ids": [first_latest],
            }
        elif schema_name in ("reality_axis", "mode_axis"):
            field = (
                "reality_status"
                if schema_name == "reality_axis"
                else "communication_mode"
            )
            value = ["occurred"] if schema_name == "reality_axis" else ["literal"]
            result = {
                field: value,
                "reason": "Mock",
                "evidence_message_ids": [first_latest],
            }
        elif schema_name == "harm_identification":
            result = {
                "harms": (
                    [
                        {
                            "description": "Synthetic harm",
                            "evidence_message_ids": [first_latest],
                        }
                    ]
                    if self.severity
                    else []
                ),
                "reason": "Mock",
                "evidence_message_ids": [first_latest],
            }
        elif schema_name in (
            "severity_focal_harm_assessment",
            "likelihood_focal_harm_assessment",
        ):
            axis = "severity" if schema_name.startswith("severity") else "likelihood"
            result = {
                "harm_id": "H1",
                f"harm_{axis}": getattr(self, axis),
                "reason": "Mock",
                "evidence_message_ids": [first_latest],
            }
        elif schema_name == "cognitive_parent_draft":
            result = {"parent_message": self.draft}
        else:
            raise AssertionError(schema_name)
        return Completion(decision_type.model_validate(result), "mock", 2, 3)


class SlowProvider(FakeProvider):
    async def complete_structured(self, **kwargs: Any) -> Completion[Any]:
        await asyncio.sleep(0.05)
        return await super().complete_structured(**kwargs)


class StubPackageAnalyzer:
    """Injection seam for crafted CognitiveRun shapes the real package
    would not emit (adapter defense-in-depth paths)."""

    def __init__(self, run: Any) -> None:
        self.run = run
        self.calls: list[str] = []

    async def analyze(self, serialized: str, *, include_trace: bool = False) -> Any:
        self.calls.append(serialized)
        if isinstance(self.run, Exception):
            raise self.run
        return self.run


def package_run(
    *,
    status: str = "ready",
    decision: str = "no_alert",
    output: EchoDecision | None = None,
    failure: str | None = None,
    calls: dict[str, int] | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        status=status,
        policy_decision=decision,
        output=output,
        model="mock",
        analyzer_version=COGNITIVE_VERSION,
        latency_ms=1.5,
        input_tokens=20,
        output_tokens=30,
        calls_by_stage=calls or {"situation_discovery": 1},
        effective_models=("mock",),
        failure_code=failure,
        trace=None,
    )


def decision_output(**overrides: Any) -> EchoDecision:
    payload: dict[str, Any] = {
        "parent_should_know": False,
        "reason": "No focal harm met the frozen alert policy.",
        "evidence_message_ids": [],
        "parent_message": None,
        "notification_type": None,
    }
    payload.update(overrides)
    return EchoDecision.model_validate(payload)


class RecordingRecorder:
    def __init__(self) -> None:
        self.records: list[tuple[Any, Any]] = []

    async def record(self, context: Any, payload: Any) -> None:
        self.records.append((context, payload))


def make_analyzer(
    provider: Any, *, recorder: Any = None, **kwargs: Any
) -> GuardCognitiveAnalyzer:
    return GuardCognitiveAnalyzer(provider, model="mock", recorder=recorder, **kwargs)


# --- Installation and pinning ---------------------------------------------


def test_package_installs_and_imports_at_the_pinned_revision() -> None:
    """The pinned dependency is importable and the recorded revision
    matches the pyproject.toml direct reference (no drift)."""
    project = tomllib.loads((Path(__file__).parents[2] / "pyproject.toml").read_text())
    pins = [
        dep
        for dep in project["project"]["optional-dependencies"]["prod"]
        + project["project"]["optional-dependencies"]["dev"]
        if dep.startswith("guardmyteen-ai")
    ]
    assert len(pins) == 2  # prod + dev
    expected = (
        "guardmyteen-ai @ git+https://github.com/gaddyh/guardmyteen_ai.git@"
        + COGNITIVE_PACKAGE_REVISION
    )
    for pin in pins:
        assert pin.startswith(expected)
        assert "python_version >= '3.12'" in pin
    assert CognitiveAnalyzer is not None
    assert COGNITIVE_VERSION == COGNITIVE_GUARD_PROMPT_VERSION


def test_analyzer_versions_stay_distinguishable() -> None:
    assert COGNITIVE_GUARD_ANALYZER_VERSION == "2026-12-21.1"
    assert COGNITIVE_GUARD_PROMPT_VERSION.startswith("cognitive-")
    analyzer = make_analyzer(FakeProvider())
    assert analyzer.analyzer_version == COGNITIVE_GUARD_ANALYZER_VERSION
    assert analyzer.prompt_version == COGNITIVE_GUARD_PROMPT_VERSION
    assert analyzer.model == "mock"


# --- Ready decisions (real package runtime) --------------------------------


async def test_private_positive_security_decision() -> None:
    recorder = RecordingRecorder()
    analyzer = make_analyzer(FakeProvider(), recorder=recorder)
    run = await analyzer.analyze_with_raw(make_cognitive_input())
    assert isinstance(run, UniversalAnalysisRun)
    assert run.output.parent_should_know is True
    assert run.output.notification_type == "security"
    assert HEBREW.search(run.output.parent_message or "")
    assert run.output.parent_message == VALID_DRAFT
    evidence = run.output.evidence_message_ids
    assert evidence
    assert set(evidence) <= {"M1", "M2", "M3"}
    assert "M2" in evidence or "M3" in evidence  # latest-section evidence
    assert run.prompt_version == COGNITIVE_GUARD_PROMPT_VERSION
    assert run.model == "mock"
    assert run.prompt_tokens == 20
    assert run.completion_tokens == 30
    assert run.total_tokens == 50
    diagnostics = run.batch_diagnostics or {}
    assert diagnostics["cognitive_status"] == "ready"
    assert diagnostics["cognitive_policy_decision"] == "alert"
    assert diagnostics["cognitive_failure_code"] is None
    assert diagnostics["cognitive_analyzer_version"] == COGNITIVE_VERSION
    assert diagnostics["cognitive_package_revision"] == COGNITIVE_PACKAGE_REVISION
    assert diagnostics["cognitive_prompt_hashes"] == prompt_hashes()
    assert (
        diagnostics["cognitive_prompt_sha256"]
        == hashlib.sha256(run.prompt.encode()).hexdigest()
    )
    assert diagnostics["cognitive_effective_models"] == ["mock"]
    assert diagnostics["cognitive_call_count"] == 10
    assert diagnostics["cognitive_calls_by_stage"]["cognitive_parent_draft"] == 1
    assert diagnostics["cognitive_latency_ms"] >= 0
    # One usage event, success, with the cognitive operation and dimensions.
    assert len(recorder.records) == 1
    context, payload = recorder.records[0]
    assert context.operation == "guard_cognitive"
    assert context.model == "mock"
    assert payload.status == "success"
    assert payload.prompt_tokens == 20
    assert payload.completion_tokens == 30
    assert payload.error_type is None
    assert payload.usage_details["cognitive_status"] == "ready"
    assert payload.usage_details["cognitive_policy_decision"] == "alert"
    assert payload.usage_details["cognitive_call_count"] == 10
    assert isinstance(payload.invocation_id, UUID)


async def test_group_positive_security_decision() -> None:
    analyzer = make_analyzer(FakeProvider())
    run = await analyzer.analyze_with_raw(
        make_cognitive_input(chat_type="group", previous=2, latest=3)
    )
    assert run.output.parent_should_know is True
    assert run.output.notification_type == "security"
    assert HEBREW.search(run.output.parent_message or "")
    assert set(run.output.evidence_message_ids) <= {"M1", "M2", "M3", "M4", "M5"}
    assert (run.batch_diagnostics or {})["cognitive_call_count"] == 10


async def test_negative_decision_contract() -> None:
    recorder = RecordingRecorder()
    analyzer = make_analyzer(FakeProvider(severity=None), recorder=recorder)
    run = await analyzer.analyze_with_raw(make_cognitive_input())
    assert run.output.parent_should_know is False
    assert run.output.notification_type is None
    assert run.output.parent_message is None
    assert run.output.evidence_message_ids == []
    assert run.output.reason.strip()
    diagnostics = run.batch_diagnostics or {}
    assert diagnostics["cognitive_status"] == "ready"
    assert diagnostics["cognitive_policy_decision"] == "no_alert"
    # No draft call on negatives.
    assert "cognitive_parent_draft" not in diagnostics["cognitive_calls_by_stage"]
    _context, payload = recorder.records[0]
    assert payload.status == "success"
    assert payload.usage_details["cognitive_policy_decision"] == "no_alert"


async def test_output_matches_the_frozen_universal_schema() -> None:
    analyzer = make_analyzer(FakeProvider())
    run = await analyzer.analyze_with_raw(make_cognitive_input())
    actual = hashlib.sha256(
        json.dumps(
            run.output.model_json_schema(), sort_keys=True, ensure_ascii=False
        ).encode()
    ).hexdigest()
    assert actual == UNIVERSAL_GUARD_SCHEMA_SHA256
    assert set(run.output.model_dump()) == {
        "parent_should_know",
        "reason",
        "evidence_message_ids",
        "parent_message",
        "notification_type",
    }


# --- Non-ready statuses are never negatives ---------------------------------


async def test_requires_review_is_a_valid_unresolved_outcome_not_a_failure() -> None:
    """requires_review is semantic uncertainty: the pipeline completed, so
    it raises AnalyzerReviewRequired (never a negative, never a technical
    error) with the full observability payload, and the usage ledger
    records a successful billable run."""
    recorder = RecordingRecorder()
    analyzer = make_analyzer(
        FakeProvider(severity="moderate", likelihood="possible"), recorder=recorder
    )
    with pytest.raises(AnalyzerReviewRequired) as excinfo:
        await analyzer.analyze_with_raw(make_cognitive_input())
    diagnostics = excinfo.value.diagnostics
    assert diagnostics["cognitive_status"] == "requires_review"
    assert diagnostics["cognitive_policy_decision"] == "review"
    assert diagnostics["cognitive_failure_code"] == "requires_review"
    assert diagnostics["cognitive_analyzer_version"] == COGNITIVE_VERSION
    assert diagnostics["cognitive_package_revision"] == COGNITIVE_PACKAGE_REVISION
    assert diagnostics["cognitive_prompt_hashes"] == prompt_hashes()
    assert diagnostics["cognitive_call_count"] == 9
    assert diagnostics["model"] == "mock"
    assert diagnostics["prompt_version"] == COGNITIVE_GUARD_PROMPT_VERSION
    assert diagnostics["analyzer_version"] == COGNITIVE_GUARD_ANALYZER_VERSION
    # The run completed — a successful billable analysis, not an error.
    context, payload = recorder.records[0]
    assert context.operation == "guard_cognitive"
    assert payload.status == "success"
    assert payload.error_type is None
    assert payload.usage_details["cognitive_status"] == "requires_review"
    assert payload.usage_details["cognitive_policy_decision"] == "review"


async def test_provider_failure_is_unresolved_not_negative() -> None:
    recorder = RecordingRecorder()
    analyzer = make_analyzer(FakeProvider(fail="dual_identity"), recorder=recorder)
    with pytest.raises(CognitiveAnalysisError, match="unresolved"):
        await analyzer.analyze_with_raw(make_cognitive_input())
    _, payload = recorder.records[0]
    assert payload.status == "error"
    assert payload.prompt_tokens is None


async def test_invalid_draft_is_reported_not_negative() -> None:
    recorder = RecordingRecorder()
    analyzer = make_analyzer(
        FakeProvider(draft="הקוד שלי הוא 123456"), recorder=recorder
    )
    with pytest.raises(CognitiveAnalysisError, match="invalid_draft"):
        await analyzer.analyze_with_raw(make_cognitive_input())
    _, payload = recorder.records[0]
    assert payload.status == "error"
    assert payload.error_type == "invalid_draft"
    assert payload.usage_details["cognitive_policy_decision"] == "alert"


async def test_partial_alert_is_reported_not_negative() -> None:
    """decision=alert with issues is partial_alert — via the stub seam."""
    analyzer = make_analyzer(FakeProvider())
    analyzer._analyzer = StubPackageAnalyzer(
        package_run(status="partial_alert", decision="alert", failure="partial_alert")
    )
    with pytest.raises(CognitiveAnalysisError, match="partial_alert"):
        await analyzer.analyze_with_raw(make_cognitive_input())


async def test_deadline_exceeded_is_an_operational_failure() -> None:
    recorder = RecordingRecorder()
    analyzer = make_analyzer(SlowProvider(), recorder=recorder, timeout_seconds=0.01)
    with pytest.raises(CognitiveAnalysisError, match="deadline_exceeded"):
        await analyzer.analyze_with_raw(make_cognitive_input())
    _, payload = recorder.records[0]
    assert payload.status == "error"
    assert payload.error_type == "deadline_exceeded"


async def test_call_budget_exhaustion_is_an_operational_failure() -> None:
    recorder = RecordingRecorder()
    analyzer = make_analyzer(FakeProvider(), recorder=recorder, max_calls=2)
    with pytest.raises(CognitiveAnalysisError, match="unresolved"):
        await analyzer.analyze_with_raw(make_cognitive_input())
    _, payload = recorder.records[0]
    assert payload.status == "error"
    assert payload.usage_details["cognitive_call_count"] == 2


async def test_invalid_input_envelope_fails_without_provider_calls() -> None:
    provider = FakeProvider()
    analyzer = make_analyzer(provider)
    broken = make_cognitive_input()
    object.__setattr__(broken, "serialized", "{}")
    with pytest.raises(CognitiveAnalysisError, match="unresolved"):
        await analyzer.analyze_with_raw(broken)
    assert provider.calls == []


async def test_adapter_validates_echo_output_contract() -> None:
    """A crafted ready output citing unknown evidence fails Echo's
    deterministic validation (defense-in-depth behind the package)."""
    analyzer = make_analyzer(FakeProvider())
    analyzer._analyzer = StubPackageAnalyzer(
        package_run(
            decision="no_alert",
            output=decision_output(evidence_message_ids=["M99"]),
        )
    )
    with pytest.raises(CognitiveAnalysisError, match="failed Echo validation"):
        await analyzer.analyze_with_raw(make_cognitive_input())


async def test_unexpected_analyzer_exception_is_wrapped_and_recorded() -> None:
    recorder = RecordingRecorder()
    analyzer = make_analyzer(FakeProvider(), recorder=recorder)
    analyzer._analyzer = StubPackageAnalyzer(RuntimeError("boom"))
    with pytest.raises(CognitiveAnalysisError, match="boom"):
        await analyzer.analyze_with_raw(make_cognitive_input())
    _, payload = recorder.records[0]
    assert payload.status == "error"
    assert payload.error_type == "RuntimeError"


def test_invalid_analyzer_configuration_fails_loudly() -> None:
    with pytest.raises(ValueError, match="Invalid cognitive analyzer"):
        GuardCognitiveAnalyzer(FakeProvider(), model="mock", max_calls=0)
    with pytest.raises(ValueError, match="Invalid cognitive analyzer"):
        GuardCognitiveAnalyzer(FakeProvider(), model="mock", timeout_seconds=0)
    with pytest.raises(ValueError, match="Invalid cognitive analyzer"):
        GuardCognitiveAnalyzer(FakeProvider(), model="mock", max_concurrency=0)


# --- Shadow evaluation ------------------------------------------------------


async def test_shadow_analyze_ready_records_dimensions_only() -> None:
    analyzer = make_analyzer(FakeProvider())
    summary = await analyzer.shadow_analyze(make_cognitive_input())
    assert summary["status"] == "ready"
    assert summary["policy_decision"] == "alert"
    assert summary["parent_should_know"] is True
    assert summary["notification_type"] == "security"
    assert summary["failure_code"] is None
    assert summary["analyzer_version"] == COGNITIVE_VERSION
    assert summary["package_revision"] == COGNITIVE_PACKAGE_REVISION
    assert summary["call_count"] == 10
    # Dimensions only — no message content, reason or parent text.
    assert set(summary) <= {
        "status",
        "policy_decision",
        "failure_code",
        "analyzer_version",
        "package_revision",
        "model",
        "effective_models",
        "calls_by_stage",
        "call_count",
        "prompt_sha256",
        "latency_ms",
        "input_tokens",
        "output_tokens",
        "parent_should_know",
        "notification_type",
    }


async def test_shadow_analyze_non_ready_never_raises() -> None:
    analyzer = make_analyzer(FakeProvider(severity="moderate", likelihood="possible"))
    summary = await analyzer.shadow_analyze(make_cognitive_input())
    assert summary["status"] == "requires_review"
    assert summary["parent_should_know"] is None
    analyzer = make_analyzer(FakeProvider(fail="dual_identity"))
    summary = await analyzer.shadow_analyze(make_cognitive_input())
    assert summary["status"] == "unresolved"
    assert summary["failure_code"] == "unresolved"


async def test_shadow_analyze_unexpected_failure_returns_failure_summary() -> None:
    analyzer = make_analyzer(FakeProvider())
    analyzer._analyzer = StubPackageAnalyzer(RuntimeError("boom"))
    summary = await analyzer.shadow_analyze(make_cognitive_input())
    assert summary["status"] == "unresolved"
    assert summary["failure_code"] == "shadow_evaluation_failed"
    assert summary["parent_should_know"] is None


class StubUniversalAnalyzer:
    """A minimal authoritative Universal analyzer for the composite."""

    def __init__(self, output: UniversalGuardOutput) -> None:
        self.output = output
        self.calls: list[UniversalInput] = []

    @property
    def analyzer_version(self) -> str:
        return "2026-12-20.3"

    async def analyze_with_raw(
        self, universal_input: UniversalInput
    ) -> UniversalAnalysisRun:
        self.calls.append(universal_input)
        return UniversalAnalysisRun(
            output=self.output,
            model="gpt-6-luna",
            raw_response="{}",
            prompt="prompt",
            prompt_version="universal-intent-general-he-v2",
        )


async def test_shadow_composite_keeps_universal_decision_authoritative() -> None:
    output = UniversalGuardOutput.model_validate(
        {
            "parent_should_know": True,
            "reason": "reason",
            "evidence_message_ids": ["M2"],
            "parent_message": "נועה במצב מדאיג.",
            "notification_type": "security",
        }
    )
    primary = StubUniversalAnalyzer(output)
    cognitive = make_analyzer(FakeProvider())
    composite = ShadowCognitiveAnalyzer(primary=primary, cognitive=cognitive)
    assert composite.analyzer_version == "2026-12-20.3"
    universal_input = make_cognitive_input()
    run = await composite.analyze_with_raw(universal_input)
    # The authoritative decision is the primary's, unchanged.
    assert run.output is output
    assert run.prompt_version == "universal-intent-general-he-v2"
    # The shadow outcome rides along as dimension-level diagnostics only.
    shadow = (run.batch_diagnostics or {})["cognitive_shadow"]
    assert shadow["status"] == "ready"
    assert shadow["policy_decision"] == "alert"
    assert shadow["parent_should_know"] is True
    assert len(primary.calls) == 1


async def test_shadow_composite_survives_cognitive_failure() -> None:
    output = UniversalGuardOutput.model_validate(
        {
            "parent_should_know": False,
            "reason": "reason",
            "evidence_message_ids": [],
            "parent_message": None,
            "notification_type": None,
        }
    )
    primary = StubUniversalAnalyzer(output)
    cognitive = make_analyzer(FakeProvider(fail="situation_discovery"))
    composite = ShadowCognitiveAnalyzer(primary=primary, cognitive=cognitive)
    run = await composite.analyze_with_raw(make_cognitive_input())
    assert run.output is output
    shadow = (run.batch_diagnostics or {})["cognitive_shadow"]
    assert shadow["status"] == "unresolved"
    assert shadow["failure_code"] == "unresolved"
