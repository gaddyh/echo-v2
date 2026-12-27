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
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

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
from echo_v2.services.guard_cognitive_taxonomy import (
    COGNITIVE_STAGE_KEYS,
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
        drop_mapping_rows: int = 0,
        cached_input_tokens: int | None = None,
        cache_write_tokens: int | None = None,
    ) -> None:
        self.cached_input_tokens = cached_input_tokens
        self.cache_write_tokens = cache_write_tokens
        self.severity = severity
        self.likelihood = likelihood
        self.fail = fail
        self.draft = draft
        self.drop_mapping_rows = drop_mapping_rows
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
            rows = [{"message_id": mid, "situation_ids": ["S1"]} for mid in latest_ids]
            result = {"mappings": rows[: len(rows) - self.drop_mapping_rows]}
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
        return Completion(
            decision_type.model_validate(result),
            "mock",
            2,
            3,
            cached_input_tokens=self.cached_input_tokens,
            cache_write_tokens=self.cache_write_tokens,
        )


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
    failure_codes: tuple[str, ...] = (),
    failure_details: dict[str, Any] | None = None,
    unmapped_situation_ids: tuple[str, ...] = (),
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
        failure_codes=failure_codes,
        failure_details=failure_details or {},
        unmapped_situation_ids=unmapped_situation_ids,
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
    # Two-tier ledger: one billable row per actual model call (10 stages
    # here) plus one non-billable batch marker, never both priced.
    assert len(recorder.records) == 11
    stage_contexts, stage_payloads = zip(*recorder.records[:10])
    assert all(c.operation == "guard_cognitive_stage" for c in stage_contexts)
    assert all(p.billable for p in stage_payloads)
    assert all(p.status == "success" for p in stage_payloads)
    assert all(
        p.prompt_tokens == 2 and p.completion_tokens == 3 for p in stage_payloads
    )
    assert all(p.cached_tokens is None for p in stage_payloads)
    assert {p.usage_details["stage"] for p in stage_payloads} == set(
        COGNITIVE_STAGE_KEYS
    )
    context, payload = recorder.records[-1]
    assert context.operation == "guard_cognitive"
    assert context.model == "mock"
    assert payload.status == "success"
    # The marker is non-billable: no cost, no token columns — the batch
    # totals live in usage_details so column sums never double count.
    assert payload.billable is False
    assert payload.prompt_tokens is None
    assert payload.completion_tokens is None
    assert payload.total_tokens is None
    assert payload.usage_details["ledger_role"] == "batch_marker"
    assert payload.usage_details["cognitive_input_tokens"] == 20
    assert payload.usage_details["cognitive_output_tokens"] == 30
    assert payload.error_type is None
    assert payload.usage_details["cognitive_status"] == "ready"
    assert payload.usage_details["cognitive_policy_decision"] == "alert"
    assert payload.usage_details["cognitive_call_count"] == 10
    assert isinstance(payload.invocation_id, UUID)
    # Every stage row links to the batch marker's invocation.
    marker_invocation = payload.invocation_id
    assert all(
        p.usage_details["parent_invocation_id"] == str(marker_invocation)
        for p in stage_payloads
    )
    # Severity and likelihood correlate by harm identifier.
    harms = diagnostics["cognitive_harm_assessments"]
    assert harms == [{"harm_id": "H1", "severity": "high", "likelihood": "evident"}]
    assert diagnostics["cognitive_event_role_counts"] == {"target": 1}
    assert diagnostics["cognitive_conversation_role_counts"] == {"recipient": 1}
    assert diagnostics["cognitive_reality_counts"] == {"occurred": 1}
    assert diagnostics["cognitive_communication_mode_counts"] == {"literal": 1}
    assert diagnostics["cognitive_invalid_label_count"] == 0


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
    _context, payload = recorder.records[-1]
    assert payload.status == "success"
    assert payload.usage_details["cognitive_policy_decision"] == "no_alert"
    assert diagnostics["cognitive_harm_assessments"] == []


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
    context, payload = recorder.records[-1]
    assert context.operation == "guard_cognitive"
    assert payload.status == "success"
    assert payload.error_type is None
    assert payload.billable is False
    assert payload.usage_details["cognitive_status"] == "requires_review"
    assert payload.usage_details["cognitive_policy_decision"] == "review"


async def test_provider_failure_is_unresolved_not_negative() -> None:
    recorder = RecordingRecorder()
    analyzer = make_analyzer(FakeProvider(fail="dual_identity"), recorder=recorder)
    with pytest.raises(CognitiveAnalysisError, match="unresolved"):
        await analyzer.analyze_with_raw(make_cognitive_input())
    # Calls that completed before the failure stay in the ledger (per-call
    # rows persisted as they complete), then the error marker.
    assert len(recorder.records) > 1
    _, payload = recorder.records[-1]
    assert payload.status == "error"
    assert payload.billable is False
    assert payload.prompt_tokens is None
    assert payload.usage_details["ledger_role"] == "batch_marker"


async def test_invalid_draft_is_reported_not_negative() -> None:
    recorder = RecordingRecorder()
    analyzer = make_analyzer(
        FakeProvider(draft="הקוד שלי הוא 123456"), recorder=recorder
    )
    with pytest.raises(CognitiveAnalysisError, match="invalid_draft"):
        await analyzer.analyze_with_raw(make_cognitive_input())
    _, payload = recorder.records[-1]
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
    # The two metered calls persisted as they completed, then the marker.
    assert len(recorder.records) == 3
    _, payload = recorder.records[-1]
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
    assert summary["cognitive_harm_assessments"] == [
        {"harm_id": "H1", "severity": "high", "likelihood": "evident"}
    ]
    # Dimensions only — no message content, reason or parent text.
    assert set(summary) <= {
        "status",
        "policy_decision",
        "failure_code",
        "failure_codes",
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
        "cognitive_harm_assessments",
        "cognitive_event_role_counts",
        "cognitive_conversation_role_counts",
        "cognitive_reality_counts",
        "cognitive_communication_mode_counts",
        "cognitive_invalid_label_count",
    }


async def test_shadow_analyze_non_ready_never_raises() -> None:
    analyzer = make_analyzer(FakeProvider(severity="moderate", likelihood="possible"))
    summary = await analyzer.shadow_analyze(make_cognitive_input())
    assert summary["status"] == "requires_review"
    assert summary["parent_should_know"] is None
    analyzer = make_analyzer(FakeProvider(fail="dual_identity"))
    summary = await analyzer.shadow_analyze(make_cognitive_input())
    assert summary["status"] == "unresolved"
    # Structured taxonomy (pinned runtime >= 81be936): the failed
    # validation rule is named specifically instead of the generic code.
    assert summary["failure_code"] == "understanding_invalid:identity"
    assert "understanding_invalid:identity" in summary["failure_codes"]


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
    assert shadow["failure_code"] == "discovery_or_mapping_error:ProviderError"


# --- Per-stage telemetry (instrumented provider) -----------------------------


def test_taxonomy_matches_the_pinned_runtime_schemas() -> None:
    """The package-free taxonomy constants equal the pinned runtime's own
    schema-building constants — categories are never invented."""
    from guardmyteen_ai import cognitive as pkg

    from echo_v2.services import guard_cognitive_taxonomy as tax

    assert tax.COGNITIVE_SEVERITY_LABELS == pkg.base_AXES["severity"][1]
    assert tax.COGNITIVE_LIKELIHOOD_LABELS == pkg.base_AXES["likelihood"][1]
    assert tax.COGNITIVE_EVENT_ROLE_LABELS == pkg.identity_EVENT
    assert tax.COGNITIVE_CONVERSATION_ROLE_LABELS == pkg.identity_CONVERSATION
    assert tax.COGNITIVE_REALITY_LABELS == pkg.understanding_REALITY_LABELS
    assert tax.COGNITIVE_COMMUNICATION_MODE_LABELS == pkg.understanding_MODE_LABELS
    assert tax.COGNITIVE_POLICY_OUTCOMES == (
        "alert",
        "no_alert",
        "review",
        "unresolved",
    )
    assert tax.COGNITIVE_RUN_STATUSES == (
        "ready",
        "requires_review",
        "partial_alert",
        "invalid_draft",
        "unresolved",
    )
    # The canonical stage keys are exactly the prompt-hash manifest keys.
    assert set(prompt_hashes()) == set(tax.COGNITIVE_STAGE_KEYS)
    assert set(tax.COGNITIVE_STAGE_SCHEMA_NAMES.values()) == set(
        tax.COGNITIVE_STAGE_KEYS
    )
    assert len(tax.COGNITIVE_STAGE_SCHEMA_NAMES) == len(tax.COGNITIVE_STAGE_KEYS)


async def test_cognitive_stage_rows_preserve_cache_telemetry() -> None:
    recorder = RecordingRecorder()
    analyzer = make_analyzer(
        FakeProvider(cached_input_tokens=1, cache_write_tokens=0),
        recorder=recorder,
    )
    await analyzer.analyze_with_raw(make_cognitive_input())
    stages = [
        p for c, p in recorder.records if c.operation == "guard_cognitive_stage"
    ]
    assert len(stages) == 10
    assert all(p.cached_tokens == 1 for p in stages)
    assert all(p.usage_details["cache_write_tokens"] == 0 for p in stages)
    marker = next(p for c, p in recorder.records if c.operation == "guard_cognitive")
    assert marker.cached_tokens is None
    assert not marker.billable


async def test_stage_rows_cover_every_canonical_stage() -> None:
    recorder = RecordingRecorder()
    analyzer = make_analyzer(FakeProvider(), recorder=recorder)
    await analyzer.analyze_with_raw(make_cognitive_input())
    stage_rows = [
        (c, p) for c, p in recorder.records if c.operation == "guard_cognitive_stage"
    ]
    assert len(stage_rows) == 10
    assert {p.usage_details["stage"] for _c, p in stage_rows} == set(
        COGNITIVE_STAGE_KEYS
    )
    # schema_name maps onto the canonical stage and call indexes are unique.
    from echo_v2.services.guard_cognitive_taxonomy import (
        COGNITIVE_STAGE_SCHEMA_NAMES,
    )

    for _c, payload in stage_rows:
        assert (
            COGNITIVE_STAGE_SCHEMA_NAMES[payload.usage_details["schema_name"]]
            == payload.usage_details["stage"]
        )
    assert sorted(p.usage_details["call_index"] for _c, p in stage_rows) == list(
        range(1, 11)
    )
    # Every stage row carries the analyzer/prompt version and package pin.
    assert all(
        p.usage_details["analyzer_version"] == COGNITIVE_VERSION
        and p.usage_details["prompt_version"] == COGNITIVE_GUARD_PROMPT_VERSION
        and p.usage_details["package_revision"] == COGNITIVE_PACKAGE_REVISION
        and p.usage_details["ledger_role"] == "provider_call"
        and p.usage_details["token_telemetry"] == "reported"
        for _c, p in stage_rows
    )


class TwoSituationProvider(FakeProvider):
    """Two situations, each identifying one harm — harm ids are
    situation-local, so both harms carry the id ``H1``."""

    def __init__(
        self,
        *,
        fail_likelihood_for: str | None = None,
        fail_severity_for: str | None = None,
    ) -> None:
        super().__init__()
        self.fail_likelihood_for = fail_likelihood_for
        self.fail_severity_for = fail_severity_for

    async def complete_structured(
        self, *, prompt: str, data: str, decision_type: Any, schema_name: str
    ) -> Completion[Any]:
        if schema_name == "situation_discovery":
            self.calls.append((schema_name, json.loads(data)))
            result: dict[str, Any] = {
                "situations": [
                    {"id": "S1", "description": "Synthetic focal event"},
                    {"id": "S2", "description": "Second focal event"},
                ]
            }
            return Completion(decision_type.model_validate(result), "mock", 2, 3)
        if schema_name == "message_mapping":
            self.calls.append((schema_name, json.loads(data)))
            convo = json.loads(data)["conversation"]
            mids = [m["id"] for m in convo["latest_messages"]]
            result = {
                "mappings": [
                    {
                        "message_id": mid,
                        "situation_ids": ["S1" if index == 0 else "S2"],
                    }
                    for index, mid in enumerate(mids)
                ]
            }
            return Completion(decision_type.model_validate(result), "mock", 2, 3)
        if schema_name in (
            "severity_focal_harm_assessment",
            "likelihood_focal_harm_assessment",
        ):
            parsed = json.loads(data)
            situation_id = parsed["situation"]["id"]
            axis = "severity" if schema_name.startswith("severity") else "likelihood"
            if axis == "likelihood" and situation_id == self.fail_likelihood_for:
                raise ProviderError("likelihood failed")
            if axis == "severity" and situation_id == self.fail_severity_for:
                raise ProviderError("severity failed")
            if situation_id == "S1":
                value = "high" if axis == "severity" else "evident"
            else:
                value = "low" if axis == "severity" else "possible"
            result = {
                "harm_id": "H1",
                f"harm_{axis}": value,
                "reason": "Mock",
                "evidence_message_ids": [parsed["mapped_latest_ids"][0]],
            }
            return Completion(decision_type.model_validate(result), "mock", 2, 3)
        return await super().complete_structured(
            prompt=prompt,
            data=data,
            decision_type=decision_type,
            schema_name=schema_name,
        )


async def test_severity_and_likelihood_correlate_by_situation_and_harm() -> None:
    """Both situations use the situation-local harm id H1 — the collector
    pairs each harm's severity with its likelihood by (situation, harm)
    identity (the situation derives from the stage schema's evidence
    window), never merging or cross-pairing the two."""
    recorder = RecordingRecorder()
    analyzer = make_analyzer(TwoSituationProvider(), recorder=recorder)
    run = await analyzer.analyze_with_raw(make_cognitive_input(latest=2))
    diagnostics = run.batch_diagnostics or {}
    assert diagnostics["cognitive_harm_assessments"] == [
        {"harm_id": "H1", "severity": "high", "likelihood": "evident"},
        {"harm_id": "H1", "severity": "low", "likelihood": "possible"},
    ]
    # Per-situation identity labels are counted per occurrence.
    assert diagnostics["cognitive_event_role_counts"] == {"target": 2}
    assert diagnostics["cognitive_reality_counts"] == {"occurred": 2}


async def test_single_message_situation_still_correlates_harm_sides() -> None:
    """A situation whose isolated evidence window holds exactly ONE
    message id exercises the pydantic edge where the stage schema
    serializes the single-id Literal as ``items.const`` instead of
    ``items.enum``. The situation key must still be derivable — otherwise
    severity and likelihood persist as two one-sided records (the
    production telemetry artifact behind inflated harm counts)."""
    analyzer = make_analyzer(FakeProvider())
    run = await analyzer.analyze_with_raw(make_cognitive_input(previous=0, latest=1))
    diagnostics = run.batch_diagnostics or {}
    assert diagnostics["cognitive_harm_assessments"] == [
        {"harm_id": "H1", "severity": "high", "likelihood": "evident"},
    ]


async def test_failed_assessment_side_records_null_counterpart() -> None:
    """A likelihood failure leaves the harm record with a None counterpart
    — never fabricated — and the batch fails as a technical failure while
    every completed call stays in the ledger."""
    recorder = RecordingRecorder()
    analyzer = make_analyzer(
        TwoSituationProvider(fail_likelihood_for="S2"), recorder=recorder
    )
    with pytest.raises(CognitiveAnalysisError):
        await analyzer.analyze_with_raw(make_cognitive_input(latest=2))
    marker = [p for c, p in recorder.records if c.operation == "guard_cognitive"][-1]
    assert marker.status == "error"
    assert marker.usage_details["cognitive_harm_assessments"] == [
        {"harm_id": "H1", "severity": "high", "likelihood": "evident"},
        {"harm_id": "H1", "severity": "low", "likelihood": None},
    ]
    # The failed likelihood call itself persisted as an error stage row.
    failed = [
        p
        for c, p in recorder.records
        if c.operation == "guard_cognitive_stage" and p.status == "error"
    ]
    assert len(failed) == 1
    assert failed[0].usage_details["stage"] == "likelihood"
    assert failed[0].error_type == "ProviderError"
    assert failed[0].usage_details["token_telemetry"] == "missing"


async def test_failed_severity_side_never_cross_pairs_across_situations() -> None:
    """Situation-scoped correlation under opposite-side failures: S1's
    severity fails while S1's likelihood succeeds, and S2 (same
    situation-local harm id H1) completes both sides. S1's likelihood
    must NOT pair with S2's severity — S1 keeps a NULL severity and S2
    keeps its own pair. (Harm-id-only pairing would mispair them.)"""
    recorder = RecordingRecorder()
    analyzer = make_analyzer(
        TwoSituationProvider(fail_severity_for="S1"), recorder=recorder
    )
    with pytest.raises(CognitiveAnalysisError):
        await analyzer.analyze_with_raw(make_cognitive_input(latest=2))
    marker = [p for c, p in recorder.records if c.operation == "guard_cognitive"][-1]
    harms = marker.usage_details["cognitive_harm_assessments"]
    assert sorted(
        harms, key=lambda r: (r["severity"] or "", r["likelihood"] or "")
    ) == [
        {"harm_id": "H1", "severity": None, "likelihood": "evident"},
        {"harm_id": "H1", "severity": "low", "likelihood": "possible"},
    ]
    # The failed severity call persisted as an error stage row.
    failed = [
        p
        for c, p in recorder.records
        if c.operation == "guard_cognitive_stage" and p.status == "error"
    ]
    assert len(failed) == 1
    assert failed[0].usage_details["stage"] == "severity"


class HangThirdCallProvider(FakeProvider):
    """Completes two calls, then hangs — cancelled by the batch deadline."""

    def __init__(self) -> None:
        super().__init__()
        self.count = 0

    async def complete_structured(self, **kwargs: Any) -> Completion[Any]:
        self.count += 1
        if self.count == 3:
            await asyncio.sleep(10)
        return await super().complete_structured(**kwargs)


async def test_calls_before_a_timeout_persist_and_cancelled_attempts_record() -> None:
    """Calls before a deadline persist as they complete; the cancelled
    in-flight attempt is recorded as an attempt with unknown usage and NO
    fabricated cost (no fallback token assumptions), via persistence
    isolated from the analyzer's deadline path."""
    recorder = RecordingRecorder()
    analyzer = make_analyzer(
        HangThirdCallProvider(), recorder=recorder, timeout_seconds=0.2
    )
    with pytest.raises(CognitiveAnalysisError, match="deadline_exceeded"):
        await analyzer.analyze_with_raw(make_cognitive_input())
    # The cancelled attempt's persistence runs as an isolated background
    # task — give the loop a beat to land it.
    for _ in range(20):
        await asyncio.sleep(0.01)
        if len(recorder.records) >= 4:
            break
    stage_rows = [
        p for c, p in recorder.records if c.operation == "guard_cognitive_stage"
    ]
    assert len(stage_rows) == 3
    completed = [p for p in stage_rows if p.status == "success"]
    assert {p.usage_details["stage"] for p in completed} == {
        "discovery",
        "latest_mapping",
    }
    cancelled = [p for p in stage_rows if p.status == "error"]
    assert len(cancelled) == 1
    assert cancelled[0].error_type == "CancelledError"
    assert cancelled[0].usage_details["cancelled"] is True
    assert cancelled[0].usage_details["token_telemetry"] == "missing"
    # Unknown usage, cost not fabricated: no fallback token assumptions.
    assert cancelled[0].prompt_tokens is None
    assert cancelled[0].completion_tokens is None
    assert cancelled[0].billable is False
    marker = [p for c, p in recorder.records if c.operation == "guard_cognitive"][-1]
    assert marker.status == "error"
    assert marker.error_type == "deadline_exceeded"
    # The meter and the collector both count the attempted call.
    assert marker.usage_details["cognitive_call_count"] == 3


async def test_concurrent_batches_isolate_telemetry() -> None:
    """Concurrent batches share the analyzer instance; the ContextVar
    collector attributes every call to its own batch (no cross-talk)."""
    recorder = RecordingRecorder()
    analyzer = make_analyzer(SlowProvider(), recorder=recorder)
    inputs = [
        make_cognitive_input(),
        make_cognitive_input(chat_type="group", previous=2, latest=3),
    ]
    await asyncio.gather(*(analyzer.analyze_with_raw(i) for i in inputs))
    stage_rows = [
        (c, p) for c, p in recorder.records if c.operation == "guard_cognitive_stage"
    ]
    markers = [(c, p) for c, p in recorder.records if c.operation == "guard_cognitive"]
    assert len(stage_rows) == 20
    assert len(markers) == 2
    by_parent: dict[str, list[Any]] = {}
    for _c, payload in stage_rows:
        by_parent.setdefault(payload.usage_details["parent_invocation_id"], []).append(
            payload
        )
    assert len(by_parent) == 2
    marker_ids = {str(p.invocation_id) for _c, p in markers}
    assert set(by_parent) == marker_ids
    for rows in by_parent.values():
        assert len(rows) == 10
        assert {p.usage_details["call_index"] for p in rows} == set(range(1, 11))
    channels = {p.usage_details["channel"] for _c, p in stage_rows}
    assert channels == {"private", "group"}


async def test_execution_mode_and_channel_recorded_on_stage_rows() -> None:
    recorder = RecordingRecorder()
    analyzer = make_analyzer(FakeProvider(), recorder=recorder, execution_mode="shadow")
    await analyzer.shadow_analyze(
        make_cognitive_input(chat_type="group", previous=2, latest=3)
    )
    stage_rows = [
        p for c, p in recorder.records if c.operation == "guard_cognitive_stage"
    ]
    assert stage_rows
    assert all(p.usage_details["execution_mode"] == "shadow" for p in stage_rows)
    assert all(p.usage_details["channel"] == "group" for p in stage_rows)


class ExplodingRecorder:
    async def record(self, context: Any, payload: Any) -> None:
        raise RuntimeError("ledger down")


async def test_telemetry_failure_never_affects_the_analyzer_decision() -> None:
    """A broken ledger (or any telemetry failure) never changes the
    analyzer outcome — the decision, its shape and its exceptions stay
    exactly as without telemetry."""
    analyzer = make_analyzer(FakeProvider(), recorder=ExplodingRecorder())
    run = await analyzer.analyze_with_raw(make_cognitive_input())
    assert run.output.parent_should_know is True
    assert run.output.notification_type == "security"
    assert run.batch_diagnostics is not None
    failing = make_analyzer(
        FakeProvider(fail="dual_identity"), recorder=ExplodingRecorder()
    )
    with pytest.raises(CognitiveAnalysisError, match="unresolved"):
        await failing.analyze_with_raw(make_cognitive_input())


async def test_collector_counts_invalid_labels_without_raising() -> None:
    """Crafted (pydantic-impossible) decisions are counted as invalid
    labels and dropped — never raised, never invented."""
    from echo_v2.services.guard_cognitive_analyzer import (
        _CognitiveTelemetryCollector,
    )

    collector = _CognitiveTelemetryCollector(
        parent_invocation_id=uuid4(),
        child_user_id="child",
        chat_id="chat@c.us",
        channel="private",
        execution_mode="production",
        model="mock",
        recorder=None,
    )
    bad_severity = SimpleNamespace(
        decision=SimpleNamespace(harm_id="H1", harm_severity=123),
        model="mock",
        input_tokens=1,
        output_tokens=1,
    )
    bad_identity = SimpleNamespace(
        decision=SimpleNamespace(
            event_role=["target", "wizard"], conversation_role="recipient"
        ),
        model="mock",
        input_tokens=1,
        output_tokens=1,
    )
    await collector.record_call(
        schema_name="severity_focal_harm_assessment",
        started=time.perf_counter(),
        result=bad_severity,
    )
    await collector.record_call(
        schema_name="dual_identity", started=time.perf_counter(), result=bad_identity
    )
    dimensions = collector.dimensions()
    assert dimensions["cognitive_invalid_label_count"] == 3
    assert dimensions["cognitive_harm_assessments"] == []
    assert dimensions["cognitive_event_role_counts"] == {"target": 1}
    assert dimensions["cognitive_conversation_role_counts"] == {}


async def test_no_content_in_recorded_telemetry() -> None:
    """Privacy: no conversation content, prompt text, stage reasons, harm
    descriptions or generated drafts ever land in the usage ledger or the
    batch diagnostics — labels and identifiers only."""
    recorder = RecordingRecorder()
    analyzer = make_analyzer(FakeProvider(), recorder=recorder)
    run = await analyzer.analyze_with_raw(make_cognitive_input())
    blob = json.dumps(
        {
            "usage": [
                {
                    "details": p.usage_details,
                    "error": p.error_type,
                    "prompt_tokens": p.prompt_tokens,
                    "completion_tokens": p.completion_tokens,
                }
                for _c, p in recorder.records
            ],
            "diagnostics": run.batch_diagnostics or {},
        },
        default=str,
        ensure_ascii=False,
    )
    assert "אני מפוחדת ממה שקורה פה" not in blob  # monitored-child message
    assert "Earlier context 1" not in blob  # previous message
    assert "Latest message 1" not in blob  # latest message
    assert "Synthetic focal event" not in blob  # situation description
    assert "Synthetic harm" not in blob  # harm description
    assert VALID_DRAFT not in blob  # generated parent draft
    assert "Mock" not in blob  # stage reasons
    assert "Identify the distinct situations" not in blob  # frozen prompt text


def test_legacy_identity_prompt_is_byte_identical_by_default() -> None:
    """Review fix 4: with ``alternative_identities`` OFF (the default —
    GUARD_IDENTITY_MODE=legacy), the identity-stage prompt is EXACTLY
    the historical cognitive prompt; the alternative-identity
    explanation is active only when Echo explicitly opts in (stable
    pseudonymized mode)."""
    from guardmyteen_ai.cognitive import (
        CognitiveAnalyzer,
        understanding_prompt,
    )

    # The default analyzer never explains alternative identity tokens.
    analyzer = CognitiveAnalyzer(FakeProvider(), model="m")
    assert analyzer.alternative_identities is False
    legacy = understanding_prompt("identity", False)
    assert "slash-separated" not in legacy
    assert "alternative identity" not in legacy
    # The opt-in variant carries the explanation.
    assert "slash-separated alternative identity token" in understanding_prompt(
        "identity", True
    )
    # Non-identity stages are identical under both settings.
    assert understanding_prompt("reality", True) == understanding_prompt(
        "reality", False
    )
    # The frozen manifest (legacy defaults) pins the ORIGINAL identity
    # prompt hash — unchanged by the stable-mode opt-in.
    assert (
        prompt_hashes()["identity"]
        == "d65fdfe5eb0149831253762d1aa15321550b7ba2813c538130b8b6e2c81d2a05"
    )


def test_stable_mode_gating_in_the_app_wiring() -> None:
    """The alternative-identity flag is plumbed from
    GUARD_IDENTITY_MODE=stable_pseudonymized only; legacy constructs the
    analyzer without it (zero prompt change)."""
    from pathlib import Path

    source = Path("src/echo_v2/app/main.py").read_text(encoding="utf-8")
    branch = source.index("if stable_identity_mode:")
    cognitive = source.index("alternative_identities=stable_identity_mode")
    assert cognitive > branch
    # The pseudonymization stage and the identity registry are also
    # constructed ONLY inside the stable branch: legacy makes zero
    # pseudonymization calls and zero identity-registry allocations.
    assert "build_guard_pseudonymization_service(" in source
    assert "PostgresGuardParticipantIdentityRepository(repos.session_factory)" in source


async def test_stubbed_structured_failure_codes_reach_the_marker() -> None:
    """Prepared for the revised AI package: when the pinned runtime
    reports the structured failure taxonomy (failure_codes — the failed
    validation rules; failure_details — mapping diagnostics), the batch
    marker carries it through. Inert with the current pin: runs without
    the fields keep the generic failure_code and no fabricated keys."""
    recorder = RecordingRecorder()
    analyzer = make_analyzer(FakeProvider(), recorder=recorder)
    analyzer._analyzer = StubPackageAnalyzer(
        package_run(
            status="unresolved",
            decision="unresolved",
            failure="latest_mapping_invalid",
            failure_codes=("latest_mapping_invalid",),
            failure_details={
                "latest_mapping": {
                    "expected_messages": 3,
                    "rows": 3,
                    "missing_messages": 0,
                    "duplicated_messages": 0,
                    "invalid_situation_refs": 1,
                }
            },
        )
    )
    with pytest.raises(CognitiveAnalysisError, match="latest_mapping_invalid"):
        await analyzer.analyze_with_raw(make_cognitive_input())
    _context, payload = recorder.records[-1]
    assert payload.usage_details["cognitive_failure_codes"] == [
        "latest_mapping_invalid"
    ]
    assert (
        payload.usage_details["cognitive_failure_details"]["latest_mapping"][
            "invalid_situation_refs"
        ]
        == 1
    )


async def test_structured_failure_codes_persist_on_real_package_failures() -> None:
    """Pinned runtime >= 81be936: a real package failure persists the
    structured taxonomy — the failed validation rules and the mapping
    diagnostics — on the batch marker. Dimensions only: message ids are
    request-local (M1..Mn) and no message text, reason or situation
    description ever reaches the telemetry."""
    recorder = RecordingRecorder()
    # An invalid latest mapping (a message row missing) fails validation
    # with structured counts.
    analyzer = make_analyzer(FakeProvider(drop_mapping_rows=1), recorder=recorder)
    with pytest.raises(CognitiveAnalysisError, match="latest_mapping_invalid"):
        await analyzer.analyze_with_raw(make_cognitive_input())
    _context, payload = recorder.records[-1]
    assert payload.status == "error"
    assert payload.error_type == "latest_mapping_invalid"
    assert payload.usage_details["cognitive_failure_code"] == ("latest_mapping_invalid")
    assert payload.usage_details["cognitive_failure_codes"] == [
        "latest_mapping_invalid"
    ]
    details = payload.usage_details["cognitive_failure_details"]
    assert details["latest_mapping"] == {
        "expected_messages": 2,
        "rows": 1,
        "missing_messages": 1,
        "duplicated_messages": 0,
        "invalid_situation_refs": 0,
    }
    assert details["window"] == {"previous_messages": 1, "latest_messages": 2}
    # Dimensions only — no message text, reasons or descriptions.
    serialized = json.dumps(payload.usage_details, ensure_ascii=False)
    assert "אני מפוחדת" not in serialized
    assert "Latest message" not in serialized


async def test_ready_runs_carry_window_dimensions_only() -> None:
    """A successful run persists no failure-rule taxonomy: the details
    carry only the window dimensions (batch/context sizes), never
    failure codes or mapping diagnostics."""
    recorder = RecordingRecorder()
    analyzer = make_analyzer(FakeProvider(), recorder=recorder)
    await analyzer.analyze_with_raw(make_cognitive_input())
    _context, payload = recorder.records[-1]
    assert payload.status == "success"
    assert "cognitive_failure_codes" not in payload.usage_details
    details = payload.usage_details["cognitive_failure_details"]
    assert details == {
        "unmapped_situation_count": 0,
        "window": {"previous_messages": 1, "latest_messages": 2},
    }
