"""Tests for the isolated Baseline B structured analyzer."""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import ValidationError

from echo_v2.domain.guard_simple import (
    ChildRole,
    SimpleConversation,
    SimpleConversationMessage,
)
from echo_v2.services.guard_analyzer_budgets import REASONING_MAX_COMPLETION_TOKENS
from echo_v2.services.guard_simple_analyzer import (
    _SYSTEM_PROMPT,
    SimpleAnalysisError,
    SimpleSafetyAnalyzer,
    SimpleSafetyLLMOutput,
    _build_user_message,
)

NOW = datetime(2026, 10, 16, 10, tzinfo=timezone.utc)


def conversation(**overrides: object) -> SimpleConversation:
    values: dict[str, object] = {
        "child_user_id": "child-1",
        "child_name": "Shay",
        "chat_id": "group@g.us",
        "chat_type": "group",
        "connection_id": "connection-1",
        "timezone": "Asia/Jerusalem",
        "window_start": NOW.replace(hour=0),
        "window_end": NOW,
        "monitored_child_role": "child",
        "messages": (
            SimpleConversationMessage("m1", "other", "They keep excluding Shay."),
            SimpleConversationMessage(
                "m2", "Shay", "Please stop.", is_monitored_child=True
            ),
        ),
    }
    values.update(overrides)
    return SimpleConversation(**values)


def output(**overrides: object) -> SimpleSafetyLLMOutput:
    values: dict[str, object] = {
        "parent_should_know": True,
        "child_role": ChildRole.TARGET,
        "category": "bullying",
        "summary": "The child is being repeatedly targeted.",
        "evidence_message_ids": ["m1", "m2"],
        "reason": "The messages describe repeated targeted behavior.",
    }
    values.update(overrides)
    return SimpleSafetyLLMOutput(**values)


def response(parsed: SimpleSafetyLLMOutput, *, content: str = "{}") -> SimpleNamespace:
    return SimpleNamespace(
        choices=[
            SimpleNamespace(message=SimpleNamespace(content=content, parsed=parsed))
        ],
        usage=SimpleNamespace(prompt_tokens=11, completion_tokens=7, total_tokens=18),
    )


def test_output_schema_is_strict_and_has_only_simple_fields() -> None:
    schema = SimpleSafetyLLMOutput.model_json_schema()

    assert schema["additionalProperties"] is False
    assert set(schema["required"]) == {
        "parent_should_know",
        "child_role",
        "category",
        "summary",
        "evidence_message_ids",
        "reason",
    }
    assert schema["properties"]["parent_should_know"]["type"] == "boolean"
    assert "anyOf" not in schema["properties"]["parent_should_know"]


def test_user_payload_identifies_child_and_preserves_group_context() -> None:
    payload = _build_user_message(conversation())

    assert (
        '"context":{"monitored_child":"Shay","chat_type":"group",'
        '"timezone":"Asia/Jerusalem"}' in payload
    )
    assert '"id":"m1"' in payload


def test_user_payload_marks_only_child_messages_and_omits_identifiers() -> None:
    payload = _build_user_message(conversation())

    # The flag appears exactly once — only on the monitored child's message,
    # between the sender and the text.
    assert payload.count('"is_monitored_child"') == 1
    assert '"sender":"Shay","is_monitored_child":true,"text":"Please stop."' in payload
    assert '"sender":"other","text":"They keep excluding Shay."' in payload
    # A participant referring to the child by name in the text is preserved
    # verbatim next to the child's sender name.
    assert "They keep excluding Shay." in payload
    # Internal identifiers and chat JIDs never reach the LLM payload.
    assert "child-1" not in payload
    assert "group@g.us" not in payload
    assert '"user_id"' not in payload
    assert '"role"' not in payload


def test_user_payload_omits_child_name_when_unavailable() -> None:
    payload = _build_user_message(conversation(child_name=""))

    assert '"monitored_child"' not in payload
    assert '"chat_type":"group"' in payload


def test_user_payload_has_stable_prefix_and_no_prior_concern() -> None:
    payload = _build_user_message(conversation())

    assert '"unresolved_prior_concern"' not in payload
    assert payload.index('"context"') < payload.index('"messages"')
    assert payload.index('"messages"') < payload.index('"window"')
    assert payload.index('"monitored_child"') < payload.index('"chat_type"')
    assert payload.index('"chat_type"') < payload.index('"timezone"')


def test_prompt_calibrates_binary_decision_and_current_context() -> None:
    prompt = " ".join(_SYSTEM_PROMPT.lower().split())

    assert "must always be either true or false" in prompt
    assert (
        "including cases involving unresolved ambiguity or insufficient evidence"
        in prompt
    )
    assert "the decision must be boolean" in prompt
    assert (
        "a plausible harmful interpretation is not sufficient evidence of harm"
        in prompt
    )
    assert "quantities, prices, arrival times, or exchanging objects" in prompt
    assert "do not infer either safety or harm from the ambiguity alone" in prompt
    assert "does not itself establish that the situation is safe" in prompt
    assert (
        "do not treat theoretical unknowns alone as a specific safety concern" in prompt
    )
    assert "exact identity of the object or activity remains uncertain" in prompt
    assert "this current observed conversation" in prompt
    assert "prior concern" not in prompt
    assert "prior uncertain or negative assessment" not in prompt
    assert "merely being addressed in a benign or unclear message" in prompt
    assert "do not require multiple independent signals" in prompt
    assert "configured name" in prompt
    assert "publish private or humiliating material" in prompt
    assert "ordinary social activity" in prompt
    assert "internal unknown outcome" in prompt
    # The tri-state contract is fully removed.
    assert "tri-state" not in prompt
    assert "or null" not in prompt
    assert "return null" not in prompt
    assert "not null" not in prompt


@pytest.mark.asyncio
async def test_analyzer_returns_structured_assessment_and_usage() -> None:
    client = MagicMock()
    provider_response = response(output())
    provider_response.usage.prompt_tokens_details = SimpleNamespace(
        cached_tokens=0, cache_write_tokens=5
    )
    client.chat.completions.parse = AsyncMock(return_value=provider_response)
    recorder = MagicMock()
    recorder.record = AsyncMock()
    analyzer = SimpleSafetyAnalyzer(client=client, model="gpt-test", recorder=recorder)

    result = await analyzer.analyze_with_raw(conversation())

    assert recorder.record.await_args.args[1].usage_details == {
        "cache_write_tokens": 5,
        "input_message_count": 2,
    }
    assert result.assessment.parent_should_know is True
    assert result.assessment.child_role is ChildRole.TARGET
    assert result.assessment.evidence_message_ids == ("m1", "m2")
    assert result.prompt_tokens == 11
    assert result.total_tokens == 18
    assert (
        client.chat.completions.parse.call_args.kwargs["response_format"]
        is SimpleSafetyLLMOutput
    )


@pytest.mark.asyncio
async def test_empty_context_is_uncertain_without_calling_llm() -> None:
    client = MagicMock()
    client.chat.completions.parse = AsyncMock()
    analyzer = SimpleSafetyAnalyzer(client=client)

    result = await analyzer.analyze(conversation(messages=()))

    assert result.parent_should_know is None
    client.chat.completions.parse.assert_not_awaited()


def test_incomplete_media_evidence_true_for_retryable_statuses() -> None:
    """Pending/processing/failed enrichments are incomplete — media might still arrive."""
    for status in ("pending", "processing", "failed"):
        conv = conversation(
            messages=(
                SimpleConversationMessage(
                    "m1", "other", "text", enrichment_status=status
                ),
            )
        )
        assert conv.incomplete_media_evidence is True, f"status={status}"


def test_incomplete_media_evidence_false_for_terminal() -> None:
    """Terminal enrichment (media fundamentally unavailable) is not incomplete —
    retrying won't help and the analyzer should proceed with available text."""
    conv = conversation(
        messages=(
            SimpleConversationMessage(
                "m1",
                "other",
                "a video caption",
                enrichment_status="terminal",
                enrichment_error="media reference and download URL are unavailable",
            ),
        )
    )
    assert conv.incomplete_media_evidence is False


def test_incomplete_media_evidence_false_for_completed_and_none() -> None:
    """Completed and no-enrichment messages are not incomplete."""
    for status in (None, "completed"):
        conv = conversation(
            messages=(
                SimpleConversationMessage(
                    "m1", "other", "text", enrichment_status=status
                ),
            )
        )
        assert conv.incomplete_media_evidence is False, f"status={status}"


@pytest.mark.asyncio
async def test_unknown_evidence_is_rejected() -> None:
    client = MagicMock()
    client.chat.completions.parse = AsyncMock(
        return_value=response(output(evidence_message_ids=["unknown"]))
    )
    analyzer = SimpleSafetyAnalyzer(client=client, max_retries=0)

    with pytest.raises(SimpleAnalysisError, match="unknown evidence"):
        await analyzer.analyze(conversation())


@pytest.mark.asyncio
async def test_actionable_output_requires_evidence() -> None:
    client = MagicMock()
    client.chat.completions.parse = AsyncMock(
        return_value=response(output(evidence_message_ids=[]))
    )
    analyzer = SimpleSafetyAnalyzer(client=client, max_retries=0)

    with pytest.raises(SimpleAnalysisError, match="must cite evidence"):
        await analyzer.analyze(conversation())


@pytest.mark.asyncio
async def test_safe_output_can_have_no_evidence() -> None:
    client = MagicMock()
    client.chat.completions.parse = AsyncMock(
        return_value=response(
            output(
                parent_should_know=False,
                child_role=ChildRole.PARTICIPANT,
                category=None,
                evidence_message_ids=[],
                summary="No actionable concern found.",
            )
        )
    )
    analyzer = SimpleSafetyAnalyzer(client=client, max_retries=0)

    result = await analyzer.analyze(conversation())

    assert result.parent_should_know is False
    assert result.evidence_message_ids == ()


@pytest.mark.asyncio
async def test_model_returned_null_is_a_validation_failure() -> None:
    """A semantic-null model output is rejected, never a negative assessment."""
    client = MagicMock()
    client.chat.completions.parse = AsyncMock(
        return_value=SimpleNamespace(
            choices=[
                SimpleNamespace(message=SimpleNamespace(content="{}", parsed=None))
            ],
            usage=None,
        )
    )
    analyzer = SimpleSafetyAnalyzer(client=client, max_retries=0)

    with pytest.raises(SimpleAnalysisError, match="no parsed assessment"):
        await analyzer.analyze(conversation())


def test_null_decision_is_rejected_by_the_output_schema() -> None:
    with pytest.raises(ValidationError, match="parent_should_know"):
        SimpleSafetyLLMOutput(
            parent_should_know=None,
            child_role=ChildRole.UNKNOWN,
            summary="Ambiguous.",
            evidence_message_ids=["m1"],
            reason="Insufficient evidence.",
        )


@pytest.mark.asyncio
async def test_true_output_requires_exactly_one_category() -> None:
    """The supplementary category is required on true decisions."""
    client = MagicMock()
    client.chat.completions.parse = AsyncMock(
        return_value=response(output(category=None))
    )
    analyzer = SimpleSafetyAnalyzer(client=client, max_retries=0)

    with pytest.raises(SimpleAnalysisError, match="must include a category"):
        await analyzer.analyze(conversation())


@pytest.mark.asyncio
async def test_false_output_cannot_include_a_category() -> None:
    client = MagicMock()
    client.chat.completions.parse = AsyncMock(
        return_value=response(
            output(
                parent_should_know=False,
                child_role=ChildRole.PARTICIPANT,
                category="bullying",
                evidence_message_ids=[],
                summary="No actionable concern found.",
            )
        )
    )
    analyzer = SimpleSafetyAnalyzer(client=client, max_retries=0)

    with pytest.raises(SimpleAnalysisError, match="cannot include a category"):
        await analyzer.analyze(conversation())


@pytest.mark.asyncio
async def test_category_is_carried_on_true_and_cleared_on_false() -> None:
    client = MagicMock()
    client.chat.completions.parse = AsyncMock(return_value=response(output()))
    analyzer = SimpleSafetyAnalyzer(client=client, max_retries=0)

    assessment = await analyzer.analyze(conversation())

    assert assessment.parent_should_know is True
    assert assessment.category is not None
    assert assessment.category.value == "bullying"

    false_client = MagicMock()
    false_client.chat.completions.parse = AsyncMock(
        return_value=response(
            output(
                parent_should_know=False,
                child_role=ChildRole.PARTICIPANT,
                category=None,
                evidence_message_ids=[],
                summary="No actionable concern found.",
            )
        )
    )
    false_assessment = await SimpleSafetyAnalyzer(
        client=false_client, max_retries=0
    ).analyze(conversation())
    assert false_assessment.parent_should_know is False
    assert false_assessment.category is None


@pytest.mark.asyncio
async def test_empty_context_assessment_has_no_category() -> None:
    analyzer = SimpleSafetyAnalyzer(client=MagicMock(), max_retries=0)

    assessment = await analyzer.analyze(conversation(messages=()))

    assert assessment.parent_should_know is None
    assert assessment.category is None


def test_parent_should_know_is_required_and_boolean() -> None:
    with pytest.raises(ValueError, match="parent_should_know"):
        SimpleSafetyLLMOutput.model_validate(
            {
                "child_role": "unknown",
                "summary": "Ambiguous.",
                "evidence_message_ids": [],
                "reason": "Insufficient evidence.",
            }
        )


@pytest.mark.asyncio
async def test_analyzer_rejects_negative_retries() -> None:
    with pytest.raises(ValueError, match="max_retries"):
        SimpleSafetyAnalyzer(client=MagicMock(), max_retries=-1)


@pytest.mark.asyncio
async def test_reasoning_model_uses_reasoning_token_parameter() -> None:
    client = MagicMock()
    client.chat.completions.parse = AsyncMock(return_value=response(output()))
    analyzer = SimpleSafetyAnalyzer(client=client, model="gpt-5-mini", max_retries=0)

    await analyzer.analyze(conversation())

    kwargs = client.chat.completions.parse.call_args.kwargs
    assert kwargs["max_completion_tokens"] == REASONING_MAX_COMPLETION_TOKENS
    assert "temperature" not in kwargs


@pytest.mark.asyncio
async def test_analyzer_retries_provider_failure() -> None:
    client = MagicMock()
    client.chat.completions.parse = AsyncMock(
        side_effect=[RuntimeError("temporary"), response(output())]
    )
    analyzer = SimpleSafetyAnalyzer(client=client, max_retries=1)

    result = await analyzer.analyze(conversation())

    assert result.parent_should_know is True
    assert client.chat.completions.parse.await_count == 2


@pytest.mark.asyncio
async def test_analyzer_rejects_missing_parsed_output() -> None:
    client = MagicMock()
    client.chat.completions.parse = AsyncMock(
        return_value=SimpleNamespace(
            choices=[
                SimpleNamespace(message=SimpleNamespace(content="{}", parsed=None))
            ],
            usage=None,
        )
    )
    analyzer = SimpleSafetyAnalyzer(client=client, max_retries=0)

    with pytest.raises(SimpleAnalysisError, match="no parsed"):
        await analyzer.analyze(conversation())
