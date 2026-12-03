"""Tests for the detection-only Guard analyzer contract."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from echo_v2.domain.ai_usage_event import AiUsageStatus
from echo_v2.services.guard_analyzer import (
    AnalysisError,
    GuardAnalysisInput,
    GuardAnalyzer,
    GuardCategory,
    GuardLLMOutput,
    GuardMessage,
    GuardSignal,
    LLMGuardAnalyzer,
    _analysis_from_output,
    _parse_llm_output,
)


def _response(content: str, parsed: GuardLLMOutput) -> SimpleNamespace:
    return SimpleNamespace(
        choices=[
            SimpleNamespace(message=SimpleNamespace(content=content, parsed=parsed))
        ]
    )


def _conversation() -> GuardAnalysisInput:
    return GuardAnalysisInput(
        child_id="child-1",
        chat_id="chat-1",
        messages=(GuardMessage(id="m1", sender="other", text="היי"),),
    )


def _output(**overrides: object) -> GuardLLMOutput:
    values: dict[str, object] = {
        "signals": [],
        "categories": [],
        "evidence_message_ids": [],
        "confidence": 1.0,
        "reason": "ok",
    }
    values.update(overrides)
    return GuardLLMOutput(**values)


def test_guard_output_schema_is_strict_and_detection_only() -> None:
    schema = GuardLLMOutput.model_json_schema()

    assert schema["additionalProperties"] is False
    assert "evidence_message_ids" in schema["required"]
    assert schema["properties"]["evidence_message_ids"]["items"]["type"] == "string"
    assert schema["$defs"]["GuardSignal"]["enum"] == [
        signal.value for signal in GuardSignal
    ]
    assert schema["$defs"]["GuardCategory"]["enum"] == [
        category.value for category in GuardCategory
    ]


def test_parse_guard_output_rejects_unknown_fields() -> None:
    with pytest.raises(AnalysisError, match="Invalid Guard output"):
        _parse_llm_output(
            '{"signals":[],"categories":[],'
            '"evidence_message_ids":[],"confidence":0.9,"reason":"ok",'
            '"summary":"unexpected"}'
        )


def test_parse_guard_output_deduplicates_signals_and_categories() -> None:
    result = _parse_llm_output(
        '{"signals":["repeated_targeting",'
        '"repeated_targeting"],'
        '"categories":["bullying","bullying"],"evidence_message_ids":[], '
        '"confidence":0.9,"reason":"pattern"}'
    )

    assert result.signals == ("repeated_targeting",)
    assert result.categories == ("bullying",)
    assert result.evidence_message_ids == ()


def test_parse_guard_output_preserves_participant_impact() -> None:
    result = _analysis_from_output(
        GuardLLMOutput.model_validate_json(
            '{"signals":["group_pile_on"],"categories":["bullying"],'
            '"evidence_message_ids":["m1"],"confidence":0.9,"reason":"pattern",'
            '"participant_impact":[{"actor":"other","target":"child",'
            '"child_position":"victim","evidence_message_ids":["m1"]}]}'
        ),
        valid_message_ids=("m1",),
    )

    assert result.participant_impact == (
        {
            "actor": "other",
            "target": "child",
            "child_position": "victim",
            "evidence_message_ids": ["m1"],
        },
    )


def test_parse_guard_output_rejects_unknown_participant_impact_evidence() -> None:
    with pytest.raises(AnalysisError, match="participant impact"):
        _analysis_from_output(
            GuardLLMOutput.model_validate_json(
                '{"signals":["group_pile_on"],"categories":["bullying"],'
                '"evidence_message_ids":["m1"],"confidence":0.9,"reason":"pattern",'
                '"participant_impact":[{"actor":"other","target":"child",'
                '"child_position":"victim","evidence_message_ids":["unknown"]}]}'
            ),
            valid_message_ids=("m1",),
        )


@pytest.mark.asyncio
async def test_analyzer_uses_pydantic_parse_path_and_evidence_ids() -> None:
    client = MagicMock()
    parsed = _output(evidence_message_ids=["m1"])
    client.chat.completions.parse = AsyncMock(
        return_value=_response(
            '{"signals":[],"categories":[],'
            '"evidence_message_ids":["m1"],"confidence":1.0,"reason":"ok"}',
            parsed,
        )
    )
    analyzer = LLMGuardAnalyzer(client=client, model="gpt-test")

    result, _raw = await analyzer.analyze_with_raw(_conversation())

    assert result.evidence_message_ids == ("m1",)
    assert (
        client.chat.completions.parse.call_args.kwargs["response_format"]
        is GuardLLMOutput
    )


@pytest.mark.asyncio
async def test_analyzer_rejects_unknown_evidence_ids() -> None:
    client = MagicMock()
    client.chat.completions.parse = AsyncMock(
        return_value=_response("{}", _output(evidence_message_ids=["unknown"]))
    )
    analyzer = LLMGuardAnalyzer(client=client, model="gpt-test", max_retries=0)

    with pytest.raises(AnalysisError, match="unknown evidence"):
        await analyzer.analyze(_conversation())


@pytest.mark.asyncio
async def test_analyzer_retries_after_invalid_parsed_output() -> None:
    client = MagicMock()
    client.chat.completions.parse = AsyncMock(
        side_effect=[
            RuntimeError("temporary API failure"),
            _response("{}", _output(evidence_message_ids=["m1"])),
        ]
    )
    analyzer = LLMGuardAnalyzer(client=client, model="gpt-test", max_retries=1)

    result = await analyzer.analyze(_conversation())

    assert result.evidence_message_ids == ("m1",)
    assert client.chat.completions.parse.await_count == 2


def test_negative_retries_rejected() -> None:
    client = MagicMock()
    with pytest.raises(ValueError, match="max_retries"):
        LLMGuardAnalyzer(client=client, max_retries=-1)


# --- protocol default ---------------------------------------------------------


@pytest.mark.asyncio
async def test_analyzer_protocol_default_analyze_raises_not_implemented() -> None:
    """The GuardAnalyzer protocol's analyze() is a stub: a class that
    inherits it without overriding raises NotImplementedError."""

    class UnimplementedAnalyzer(GuardAnalyzer):
        pass

    analyzer = UnimplementedAnalyzer()
    with pytest.raises(NotImplementedError):
        await analyzer.analyze(GuardAnalysisInput(child_id="child-1", chat_id="chat-1"))


# --- empty conversation short-circuit -------------------------------------------


@pytest.mark.asyncio
async def test_analyze_empty_conversation_returns_without_llm_call() -> None:
    client = MagicMock()
    analyzer = LLMGuardAnalyzer(client=client, model="gpt-test")

    result, raw = await analyzer.analyze_with_raw(
        GuardAnalysisInput(child_id="child-1", chat_id="chat-1")
    )

    assert result.confidence == 1.0
    assert result.reason == "No messages to analyze."
    assert result.model == "gpt-test"
    assert result.analyzer_version
    assert raw == ""
    client.chat.completions.parse.assert_not_called()


# --- model-dependent request shaping ---------------------------------------------


@pytest.mark.asyncio
async def test_analyzer_reasoning_model_omits_temperature_and_raises_token_cap() -> (
    None
):
    """GPT-5+ reasoning models only support the default temperature and need
    a higher completion budget."""
    client = MagicMock()
    client.chat.completions.parse = AsyncMock(return_value=_response("{}", _output()))
    analyzer = LLMGuardAnalyzer(client=client, model="gpt-5.6-luna")

    await analyzer.analyze(_conversation())

    kwargs = client.chat.completions.parse.call_args.kwargs
    assert kwargs["max_completion_tokens"] == 4000
    assert "temperature" not in kwargs


@pytest.mark.asyncio
async def test_analyzer_regular_model_sets_temperature_zero() -> None:
    client = MagicMock()
    client.chat.completions.parse = AsyncMock(return_value=_response("{}", _output()))
    analyzer = LLMGuardAnalyzer(client=client, model="gpt-4.1")

    await analyzer.analyze(_conversation())

    kwargs = client.chat.completions.parse.call_args.kwargs
    assert kwargs["temperature"] == 0
    assert kwargs["max_completion_tokens"] == 400


# --- invalid parsed-output handling ------------------------------------------------


def _raw_response(content: str, parsed: object) -> SimpleNamespace:
    return SimpleNamespace(
        choices=[
            SimpleNamespace(message=SimpleNamespace(content=content, parsed=parsed))
        ]
    )


@pytest.mark.asyncio
async def test_analyzer_rejects_missing_parsed_output() -> None:
    client = MagicMock()
    client.chat.completions.parse = AsyncMock(
        return_value=_raw_response("{}", parsed=None)
    )
    analyzer = LLMGuardAnalyzer(client=client, model="gpt-test", max_retries=0)

    with pytest.raises(AnalysisError, match="no parsed analysis"):
        await analyzer.analyze(_conversation())


@pytest.mark.asyncio
async def test_analyzer_rejects_unexpected_parsed_output_type() -> None:
    client = MagicMock()
    client.chat.completions.parse = AsyncMock(
        return_value=_raw_response("{}", parsed={"signals": []})
    )
    analyzer = LLMGuardAnalyzer(client=client, model="gpt-test", max_retries=0)

    with pytest.raises(AnalysisError, match="unexpected parsed output"):
        await analyzer.analyze(_conversation())


@pytest.mark.asyncio
async def test_analyzer_retries_after_invalid_analysis_result() -> None:
    """An AnalysisError on one attempt (invalid output) is retried; the next
    attempt's valid result is returned."""
    client = MagicMock()
    client.chat.completions.parse = AsyncMock(
        side_effect=[
            _response("{}", _output(evidence_message_ids=["unknown"])),
            _response("{}", _output(evidence_message_ids=["m1"])),
        ]
    )
    analyzer = LLMGuardAnalyzer(client=client, model="gpt-test", max_retries=1)

    result = await analyzer.analyze(_conversation())

    assert result.evidence_message_ids == ("m1",)
    assert client.chat.completions.parse.await_count == 2


@pytest.mark.asyncio
async def test_analyzer_raises_after_exhausting_retries_on_api_error() -> None:
    client = MagicMock()
    client.chat.completions.parse = AsyncMock(side_effect=RuntimeError("api down"))
    analyzer = LLMGuardAnalyzer(client=client, model="gpt-test", max_retries=1)

    with pytest.raises(AnalysisError, match="LLM request failed"):
        await analyzer.analyze(_conversation())

    assert client.chat.completions.parse.await_count == 2


# --- fenced (markdown-wrapped) LLM output ------------------------------------------


def test_parse_guard_output_strips_markdown_code_fence() -> None:
    result = _parse_llm_output(
        '```json\n{"signals":[],"categories":[],'
        '"evidence_message_ids":[],"confidence":0.9,"reason":"ok"}\n```'
    )

    assert result.reason == "ok"
    assert result.signals == ()
    assert result.confidence == 0.9


def test_parse_guard_output_strips_code_fence_without_newline() -> None:
    result = _parse_llm_output(
        '```{"signals":[],"categories":[],'
        '"evidence_message_ids":[],"confidence":0.9,"reason":"ok"}```'
    )

    assert result.reason == "ok"
    assert result.signals == ()


# --- output-contract validation rejections -------------------------------------------


def test_analysis_from_output_rejects_category_without_supporting_signal() -> None:
    with pytest.raises(AnalysisError, match="no supporting signal"):
        _analysis_from_output(
            GuardLLMOutput.model_validate_json(
                '{"signals":["help_request"],"categories":["bullying"],'
                '"evidence_message_ids":[],"confidence":0.9,"reason":"pattern"}'
            ),
            valid_message_ids=("m1",),
        )


def test_analysis_from_output_rejects_duplicate_evidence_ids() -> None:
    with pytest.raises(AnalysisError, match="duplicate evidence"):
        _analysis_from_output(
            GuardLLMOutput.model_validate_json(
                '{"signals":[],"categories":[],'
                '"evidence_message_ids":["m1","m1"],"confidence":0.9,"reason":"ok"}'
            ),
            valid_message_ids=("m1",),
        )


# --- AI usage recording ----------------------------------------------------------------


@pytest.mark.asyncio
async def test_analyzer_records_usage_on_success() -> None:
    usage = SimpleNamespace(prompt_tokens=10, completion_tokens=5, total_tokens=15)
    client = MagicMock()
    client.chat.completions.parse = AsyncMock(
        return_value=SimpleNamespace(
            choices=[
                SimpleNamespace(message=SimpleNamespace(content="{}", parsed=_output()))
            ],
            usage=usage,
        )
    )
    recorder = MagicMock()
    recorder.record = AsyncMock()
    analyzer = LLMGuardAnalyzer(client=client, model="gpt-test", recorder=recorder)

    await analyzer.analyze(_conversation())

    recorder.record.assert_awaited_once()
    context, payload = recorder.record.await_args.args
    assert context.operation == "guard_security"
    assert context.provider == "openai"
    assert context.child_user_id == "child-1"
    assert context.logical_ref == "guard_security:child-1:chat-1"
    assert payload.status == AiUsageStatus.SUCCESS
    assert payload.prompt_tokens == 10
    assert payload.completion_tokens == 5
    assert payload.total_tokens == 15
    assert payload.error_type is None


@pytest.mark.asyncio
async def test_analyzer_records_usage_on_error_without_tokens() -> None:
    client = MagicMock()
    client.chat.completions.parse = AsyncMock(side_effect=RuntimeError("api down"))
    recorder = MagicMock()
    recorder.record = AsyncMock()
    analyzer = LLMGuardAnalyzer(
        client=client, model="gpt-test", max_retries=0, recorder=recorder
    )

    with pytest.raises(AnalysisError, match="LLM request failed"):
        await analyzer.analyze(_conversation())

    recorder.record.assert_awaited_once()
    _context, payload = recorder.record.await_args.args
    assert payload.status == AiUsageStatus.ERROR
    assert payload.error_type == "RuntimeError"
    assert payload.prompt_tokens is None
    assert payload.completion_tokens is None
    assert payload.total_tokens is None
