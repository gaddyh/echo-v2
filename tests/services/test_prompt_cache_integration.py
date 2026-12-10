"""Integration tests for prompt caching across all four Guard components."""

from __future__ import annotations

import json
from typing import Any

import pytest

from echo_v2.domain.guard_simple import (
    SimpleConversation,
    SimpleConversationMessage,
)
from echo_v2.services.guard_exposure_analyzer import (
    ExposureAnalysisError,
    ExposureAnalyzer,
)
from echo_v2.services.guard_judge import GuardJudge
from echo_v2.services.guard_simple_analyzer import (
    SimpleAnalysisError,
    SimpleSafetyAnalyzer,
)
from echo_v2.services.prompt_cache import build_cacheable_content


def _conversation(
    messages: int = 15, *, child_id: str = "test-child"
) -> SimpleConversation:
    from datetime import datetime, timezone

    return SimpleConversation(
        child_user_id=child_id,
        child_name="Test Child",
        chat_id="test-chat",
        chat_type="group",
        connection_id="test-conn",
        timezone="Asia/Jerusalem",
        window_start=datetime(2026, 11, 29, 0, 0, tzinfo=timezone.utc),
        window_end=datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc),
        monitored_child_role="child",
        messages=tuple(
            SimpleConversationMessage(
                id=f"m{i}",
                sender="child" if i % 3 == 0 else "other",
                text=f"Message {i}",
            )
            for i in range(1, messages + 1)
        ),
    )


class _MockCompletions:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def parse(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        raise RuntimeError("mock — only inspecting request structure")


class _MockClient:
    def __init__(self) -> None:
        self.chat = type("Chat", (), {"completions": _MockCompletions()})()


class TestSecurityAnalyzerIntegration:
    def test_caching_disabled_sends_plain_string(self):
        client = _MockClient()
        analyzer = SimpleSafetyAnalyzer(
            client, model="gpt-6-luna", max_retries=0, prompt_caching=False
        )
        conv = _conversation(15)
        with pytest.raises(SimpleAnalysisError):
            import asyncio

            asyncio.run(analyzer.analyze_with_raw(conv))
        call = client.chat.completions.calls[0]
        user_msg = call["messages"][1]
        assert user_msg["role"] == "user"
        assert isinstance(user_msg["content"], str)
        assert "prompt_cache_options" not in call

    def test_caching_enabled_sends_content_blocks(self):
        client = _MockClient()
        analyzer = SimpleSafetyAnalyzer(
            client, model="gpt-6-luna", max_retries=0, prompt_caching=True
        )
        conv = _conversation(15)
        with pytest.raises(SimpleAnalysisError):
            import asyncio

            asyncio.run(analyzer.analyze_with_raw(conv))
        call = client.chat.completions.calls[0]
        user_msg = call["messages"][1]
        assert user_msg["role"] == "user"
        assert isinstance(user_msg["content"], list)
        assert all(
            block.get("prompt_cache_breakpoint") == {"mode": "explicit"}
            for block in user_msg["content"]
        )
        assert call.get("prompt_cache_options") == {"mode": "explicit"}

    def test_cached_blocks_concatenate_to_original(self):
        client = _MockClient()
        analyzer = SimpleSafetyAnalyzer(
            client, model="gpt-6-luna", max_retries=0, prompt_caching=True
        )
        conv = _conversation(15)
        with pytest.raises(SimpleAnalysisError):
            import asyncio

            asyncio.run(analyzer.analyze_with_raw(conv))
        call = client.chat.completions.calls[0]
        blocks = call["messages"][1]["content"]
        joined = "".join(block["text"] for block in blocks)

        # Reconstruct what the uncached request would have been
        uncached_client = _MockClient()
        uncached_analyzer = SimpleSafetyAnalyzer(
            uncached_client, model="gpt-6-luna", max_retries=0, prompt_caching=False
        )
        with pytest.raises(SimpleAnalysisError):
            asyncio.run(uncached_analyzer.analyze_with_raw(conv))
        original = uncached_client.chat.completions.calls[0]["messages"][1]["content"]
        assert joined == original


class TestExposureAnalyzerIntegration:
    def test_caching_disabled_sends_plain_string(self):
        client = _MockClient()
        analyzer = ExposureAnalyzer(
            client, model="gpt-6-luna", max_retries=0, prompt_caching=False
        )
        conv = _conversation(15)
        with pytest.raises(ExposureAnalysisError):
            import asyncio

            asyncio.run(analyzer.analyze_with_raw(conv))
        call = client.chat.completions.calls[0]
        assert isinstance(call["messages"][1]["content"], str)
        assert "prompt_cache_options" not in call

    def test_caching_enabled_sends_content_blocks(self):
        client = _MockClient()
        analyzer = ExposureAnalyzer(
            client, model="gpt-6-luna", max_retries=0, prompt_caching=True
        )
        conv = _conversation(15)
        with pytest.raises(ExposureAnalysisError):
            import asyncio

            asyncio.run(analyzer.analyze_with_raw(conv))
        call = client.chat.completions.calls[0]
        assert isinstance(call["messages"][1]["content"], list)
        assert call.get("prompt_cache_options") == {"mode": "explicit"}


class TestGuardJudgeIntegration:
    def test_caching_disabled_sends_plain_string(self):
        client = _MockClient()
        judge = GuardJudge(
            guard_type="security",
            client=client,
            provider="openai",
            model="gpt-6-luna",
            max_retries=0,
            prompt_caching=False,
        )
        with pytest.raises((RuntimeError, ValueError)):
            import asyncio

            asyncio.run(
                judge.evaluate(
                    serialized_input=json.dumps({"messages": [{"id": "m1"}]}),
                    analyzer_output={"parent_should_know": True},
                    assessment_id="a1",
                    analyzer_model="gpt-6-luna",
                    analyzer_prompt_version="v1",
                    analyzer_version="v1",
                    analyzer_policy="policy",
                    policy_version="v1",
                    context_hash="hash",
                )
            )
        call = client.chat.completions.calls[0]
        assert isinstance(call["messages"][1]["content"], str)
        assert "prompt_cache_options" not in call

    def test_caching_enabled_sends_content_blocks(self):
        client = _MockClient()
        judge = GuardJudge(
            guard_type="security",
            client=client,
            provider="openai",
            model="gpt-6-luna",
            max_retries=0,
            prompt_caching=True,
        )
        with pytest.raises((RuntimeError, ValueError)):
            import asyncio

            asyncio.run(
                judge.evaluate(
                    serialized_input=json.dumps({"messages": [{"id": "m1"}]}),
                    analyzer_output={"parent_should_know": True},
                    assessment_id="a1",
                    analyzer_model="gpt-6-luna",
                    analyzer_prompt_version="v1",
                    analyzer_version="v1",
                    analyzer_policy="policy",
                    policy_version="v1",
                    context_hash="hash",
                )
            )
        call = client.chat.completions.calls[0]
        assert isinstance(call["messages"][1]["content"], list)
        assert call.get("prompt_cache_options") == {"mode": "explicit"}

    def test_exposure_judge_also_works_with_caching(self):
        client = _MockClient()
        judge = GuardJudge(
            guard_type="exposure",
            client=client,
            provider="openai",
            model="gpt-6-luna",
            max_retries=0,
            prompt_caching=True,
        )
        with pytest.raises((RuntimeError, ValueError)):
            import asyncio

            asyncio.run(
                judge.evaluate(
                    serialized_input=json.dumps({"messages": [{"id": "m1"}]}),
                    analyzer_output={"significant_exposure": True},
                    assessment_id="a1",
                    analyzer_model="gpt-6-luna",
                    analyzer_prompt_version="v1",
                    analyzer_version="v1",
                    analyzer_policy="policy",
                    policy_version="v1",
                    context_hash="hash",
                )
            )
        call = client.chat.completions.calls[0]
        assert isinstance(call["messages"][1]["content"], list)


class TestSharedUtilityAcrossComponents:
    def test_security_and_exposure_use_same_utility(self):
        """Both analyzers must produce blocks via the same shared function."""
        from echo_v2.services.guard_conversation_payload import (
            serialize_production_input,
        )

        conv = _conversation(15)

        security_serialized = serialize_production_input(conv, guard_type="security")
        exposure_serialized = serialize_production_input(conv, guard_type="exposure")

        security_result = build_cacheable_content(security_serialized)
        exposure_result = build_cacheable_content(exposure_serialized)

        assert isinstance(security_result.content, list)
        assert isinstance(exposure_result.content, list)

        # Both must produce valid block structures
        for result in (security_result, exposure_result):
            blocks = result.content
            assert all(block["type"] == "text" for block in blocks)
            assert all("prompt_cache_breakpoint" in block for block in blocks)
            assert result.request_options == {
                "prompt_cache_options": {"mode": "explicit"}
            }

    def test_default_flag_is_disabled(self):
        """New analyzers must default to prompt_caching=False."""
        client = _MockClient()
        analyzer = SimpleSafetyAnalyzer(client, model="gpt-6-luna")
        assert analyzer._prompt_caching is False

        exposure = ExposureAnalyzer(client, model="gpt-6-luna")
        assert exposure._prompt_caching is False
