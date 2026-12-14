"""Tests for the Newsletter Guard structured analyzer."""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from echo_v2.domain.guard_newsletter import NewsletterAssessment
from echo_v2.domain.guard_simple import SimpleConversation, SimpleConversationMessage
from echo_v2.services.guard_analyzer_budgets import REASONING_MAX_COMPLETION_TOKENS
from echo_v2.services.guard_newsletter_analyzer import (
    _SYSTEM_PROMPT,
    NEWSLETTER_GUARD_ANALYZER_VERSION,
    NEWSLETTER_GUARD_PROMPT_VERSION,
    NewsletterAnalysisError,
    NewsletterAnalyzer,
    NewsletterLLMOutput,
    _build_user_message,
)

NOW = datetime(2026, 12, 13, 10, tzinfo=timezone.utc)


def channel_conversation(**overrides: object) -> SimpleConversation:
    values: dict[str, object] = {
        "child_user_id": "child-1",
        # Production parity: no child name is ever serialized.
        "child_name": "",
        "chat_id": "channel@newsletter",
        "chat_type": "channel",
        "connection_id": "connection-1",
        "timezone": "Asia/Jerusalem",
        "window_start": NOW.replace(hour=0),
        "window_end": NOW,
        "monitored_child_role": "child",
        "messages": (
            SimpleConversationMessage("m1", "other", "Morning from the channel!"),
            SimpleConversationMessage(
                "m2",
                "other",
                "Join our adults-only private channel: https://example.com/x",
            ),
        ),
    }
    values.update(overrides)
    return SimpleConversation(**values)


def output(**overrides: object) -> NewsletterLLMOutput:
    values: dict[str, object] = {
        "parent_should_know": True,
        "category": "sexual_content",
        "summary": "הערוץ פרסם הזמנה לערוץ תוכן למבוגרים.",
        "evidence_message_ids": ["m2"],
        "reason": "The channel posted an invitation to an adults-only channel.",
    }
    values.update(overrides)
    return NewsletterLLMOutput(**values)


def response(parsed: NewsletterLLMOutput) -> SimpleNamespace:
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="{}", parsed=parsed))],
        usage=SimpleNamespace(prompt_tokens=11, completion_tokens=7, total_tokens=18),
    )


def test_output_schema_is_strict_with_minimal_fields() -> None:
    schema = NewsletterLLMOutput.model_json_schema()
    assert schema["additionalProperties"] is False
    assert set(schema["required"]) == {
        "parent_should_know",
        "category",
        "summary",
        "reason",
        "evidence_message_ids",
    }


def test_unknown_fields_are_rejected() -> None:
    with pytest.raises(ValidationError):
        NewsletterLLMOutput(
            parent_should_know=True,
            summary="s",
            reason="r",
            evidence_message_ids=["m1"],
            child_role="target",
        )


async def test_analyze_returns_valid_assessment() -> None:
    client = SimpleNamespace(
        chat=SimpleNamespace(
            completions=SimpleNamespace(parse=AsyncParse(response(output())))
        )
    )
    analyzer = NewsletterAnalyzer(client=client)
    assessment = await analyzer.analyze(channel_conversation())
    assert isinstance(assessment, NewsletterAssessment)
    assert assessment.parent_should_know is True
    assert assessment.evidence_message_ids == ("m2",)
    assert assessment.model == "gpt-6-luna"
    assert assessment.prompt_version == NEWSLETTER_GUARD_PROMPT_VERSION
    assert assessment.analyzer_version == NEWSLETTER_GUARD_ANALYZER_VERSION


async def test_empty_context_returns_operational_null() -> None:
    analyzer = NewsletterAnalyzer(client=None)
    run = await analyzer.analyze_with_raw(channel_conversation(messages=()))
    assert run.assessment.parent_should_know is None
    assert run.assessment.category is None
    assert run.assessment.diagnostics == {"empty_context": True}
    assert run.assessment.model == "gpt-6-luna"


async def test_true_without_category_is_rejected() -> None:
    client = SimpleNamespace(
        chat=SimpleNamespace(
            completions=SimpleNamespace(
                parse=AsyncParse(response(output(category=None)))
            )
        )
    )
    analyzer = NewsletterAnalyzer(client=client)
    with pytest.raises(NewsletterAnalysisError, match="must include a category"):
        await analyzer.analyze(channel_conversation())


async def test_false_with_category_is_rejected() -> None:
    client = SimpleNamespace(
        chat=SimpleNamespace(
            completions=SimpleNamespace(
                parse=AsyncParse(
                    response(
                        output(
                            parent_should_know=False,
                            category="sexual_content",
                            evidence_message_ids=[],
                        )
                    )
                )
            )
        )
    )
    analyzer = NewsletterAnalyzer(client=client)
    with pytest.raises(NewsletterAnalysisError, match="cannot include a category"):
        await analyzer.analyze(channel_conversation())


async def test_category_is_carried_on_true_and_cleared_on_false() -> None:
    client = SimpleNamespace(
        chat=SimpleNamespace(
            completions=SimpleNamespace(parse=AsyncParse(response(output())))
        )
    )
    analyzer = NewsletterAnalyzer(client=client)
    assessment = await analyzer.analyze(channel_conversation())
    assert assessment.parent_should_know is True
    assert assessment.category is not None
    assert assessment.category.value == "sexual_content"

    false_client = SimpleNamespace(
        chat=SimpleNamespace(
            completions=SimpleNamespace(
                parse=AsyncParse(
                    response(
                        output(
                            parent_should_know=False,
                            category=None,
                            evidence_message_ids=[],
                        )
                    )
                )
            )
        )
    )
    false_assessment = await NewsletterAnalyzer(client=false_client).analyze(
        channel_conversation()
    )
    assert false_assessment.parent_should_know is False
    assert false_assessment.category is None


async def test_true_without_evidence_is_rejected() -> None:
    client = SimpleNamespace(
        chat=SimpleNamespace(
            completions=SimpleNamespace(
                parse=AsyncParse(response(output(evidence_message_ids=[])))
            )
        )
    )
    analyzer = NewsletterAnalyzer(client=client)
    with pytest.raises(NewsletterAnalysisError):
        await analyzer.analyze(channel_conversation())


async def test_false_with_evidence_is_rejected() -> None:
    client = SimpleNamespace(
        chat=SimpleNamespace(
            completions=SimpleNamespace(
                parse=AsyncParse(
                    response(
                        output(parent_should_know=False, evidence_message_ids=["m1"])
                    )
                )
            )
        )
    )
    analyzer = NewsletterAnalyzer(client=client)
    with pytest.raises(NewsletterAnalysisError):
        await analyzer.analyze(channel_conversation())


async def test_unknown_evidence_id_is_rejected() -> None:
    client = SimpleNamespace(
        chat=SimpleNamespace(
            completions=SimpleNamespace(
                parse=AsyncParse(response(output(evidence_message_ids=["nope"])))
            )
        )
    )
    analyzer = NewsletterAnalyzer(client=client)
    with pytest.raises(NewsletterAnalysisError):
        await analyzer.analyze(channel_conversation())


async def test_duplicate_evidence_ids_are_rejected() -> None:
    client = SimpleNamespace(
        chat=SimpleNamespace(
            completions=SimpleNamespace(
                parse=AsyncParse(response(output(evidence_message_ids=["m2", "m2"])))
            )
        )
    )
    analyzer = NewsletterAnalyzer(client=client)
    with pytest.raises(NewsletterAnalysisError):
        await analyzer.analyze(channel_conversation())


def test_user_message_omits_child_name_and_carries_channel_type() -> None:
    import json

    serialized = _build_user_message(channel_conversation())
    payload = json.loads(serialized)
    assert "monitored_child" not in payload["context"]
    assert payload["context"]["chat_type"] == "channel"
    assert payload["messages"][0]["sender"] == "other"
    assert "window" in payload
    # Stable prefix order: context → messages → window.
    assert list(payload) == ["context", "messages", "window"]


def test_system_prompt_covers_extended_taxonomy_and_interaction_neutrality() -> None:
    for term in (
        "drugs or controlled substances",
        "gambling or betting promotions",
        "scams and fraudulent solicitations",
    ):
        assert term in _SYSTEM_PROMPT
    assert "never state or imply that the child read" in _SYSTEM_PROMPT


async def test_reasoning_model_budget_applied() -> None:
    captured: dict[str, object] = {}

    class CapturingParse:
        async def __call__(self, **kwargs: object) -> object:
            captured.update(kwargs)
            return response(output())

    client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(parse=CapturingParse()))
    )
    analyzer = NewsletterAnalyzer(client=client)
    await analyzer.analyze(channel_conversation())
    assert captured["max_completion_tokens"] == REASONING_MAX_COMPLETION_TOKENS
    assert "temperature" not in captured


class AsyncParse:
    """Wraps a parsed response object in an awaitable call."""

    def __init__(self, value: object) -> None:
        self._value = value

    async def __call__(self, **kwargs: object) -> object:
        return self._value


class FlakyParse:
    """Fails the first call with a provider error, then succeeds."""

    def __init__(self, value: object) -> None:
        self._value = value
        self.calls = 0

    async def __call__(self, **kwargs: object) -> object:
        self.calls += 1
        if self.calls == 1:
            raise ConnectionError("transient provider failure")
        return self._value


class RecordingUsage:
    def __init__(self) -> None:
        self.recorded: list[tuple[object, object]] = []

    async def record(self, context, payload) -> None:
        self.recorded.append((context, payload))


async def test_provider_failure_is_retried_and_recorded() -> None:
    parse = FlakyParse(response(output()))
    client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(parse=parse))
    )
    recorder = RecordingUsage()
    analyzer = NewsletterAnalyzer(client=client, max_retries=1, recorder=recorder)
    assessment = await analyzer.analyze(channel_conversation())
    assert assessment.parent_should_know is True
    assert parse.calls == 2
    # One error attempt + one success attempt recorded.
    statuses = [payload.status for _ctx, payload in recorder.recorded]
    assert statuses == ["error", "success"]
    contexts = [ctx for ctx, _payload in recorder.recorded]
    assert all(ctx.operation == "guard_newsletter" for ctx in contexts)
    # Provider-call latency is recorded in the AI usage ledger.
    durations = [payload.duration_ms for _ctx, payload in recorder.recorded]
    assert all(d is not None and d > 0 for d in durations)


async def test_no_recorder_is_a_noop() -> None:
    # The production AiUsageRecorder is internally best-effort (never
    # raises); with no recorder wired the analyzer must also run clean.
    client = SimpleNamespace(
        chat=SimpleNamespace(
            completions=SimpleNamespace(parse=AsyncParse(response(output())))
        )
    )
    analyzer = NewsletterAnalyzer(client=client, recorder=None)
    assessment = await analyzer.analyze(channel_conversation())
    assert assessment.parent_should_know is True


async def test_exhausted_retries_raise() -> None:
    parse = FlakyParse(response(output()))
    client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(parse=parse))
    )
    analyzer = NewsletterAnalyzer(client=client, max_retries=0)
    with pytest.raises(NewsletterAnalysisError):
        await analyzer.analyze(channel_conversation())
