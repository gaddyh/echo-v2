"""Integration tests for static-prefix prompt caching across Guard components."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from typing import Any

from echo_v2.domain.guard_simple import (
    SimpleConversation,
    SimpleConversationMessage,
)
from echo_v2.services.guard_exposure_analyzer import (
    ExposureAnalysisError,
    ExposureAnalyzer,
)
from echo_v2.services.guard_judge import (
    GuardJudge,
    _judge_static_prefix_blocks,
    _serialize_judge_request,
)
from echo_v2.services.guard_simple_analyzer import (
    SimpleAnalysisError,
    SimpleSafetyAnalyzer,
)


def _conversation(
    messages: int = 15, *, child_id: str = "test-child"
) -> SimpleConversation:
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


def _run(analyzer: Any, conversation: SimpleConversation) -> dict[str, Any]:
    try:
        asyncio.run(analyzer.analyze_with_raw(conversation))
    except (SimpleAnalysisError, ExposureAnalysisError):
        pass
    client = analyzer._client
    return client.chat.completions.calls[0]


class TestSecurityAnalyzer:
    def test_caching_disabled_sends_plain_strings(self):
        client = _MockClient()
        analyzer = SimpleSafetyAnalyzer(
            client, model="gpt-6-luna", max_retries=0, prompt_caching=False
        )
        call = _run(analyzer, _conversation(15))
        system_msg, user_msg = call["messages"]
        assert isinstance(system_msg["content"], str)
        assert isinstance(user_msg["content"], str)
        assert "prompt_cache_options" not in call

    def test_caching_enabled_puts_single_breakpoint_on_system_message(self):
        client = _MockClient()
        analyzer = SimpleSafetyAnalyzer(
            client, model="gpt-6-luna", max_retries=0, prompt_caching=True
        )
        call = _run(analyzer, _conversation(15))
        system_msg, user_msg = call["messages"]
        assert isinstance(system_msg["content"], list)
        assert len(system_msg["content"]) == 1
        block = system_msg["content"][0]
        assert block["prompt_cache_breakpoint"] == {"mode": "explicit"}
        assert block["type"] == "text"
        # The user message stays a plain string after the last breakpoint.
        assert isinstance(user_msg["content"], str)
        assert call["prompt_cache_options"] == {"mode": "explicit"}

    def test_cached_request_renders_identical_prompt(self):
        off_call = _run(
            SimpleSafetyAnalyzer(
                _MockClient(), model="gpt-6-luna", max_retries=0, prompt_caching=False
            ),
            _conversation(15),
        )
        on_call = _run(
            SimpleSafetyAnalyzer(
                _MockClient(), model="gpt-6-luna", max_retries=0, prompt_caching=True
            ),
            _conversation(15),
        )
        on_system = on_call["messages"][0]["content"]
        if isinstance(on_system, list):
            on_system = "".join(block["text"] for block in on_system)
        assert on_system == off_call["messages"][0]["content"]
        assert on_call["messages"][1]["content"] == off_call["messages"][1]["content"]


class TestExposureAnalyzer:
    def test_caching_disabled_sends_plain_strings(self):
        client = _MockClient()
        analyzer = ExposureAnalyzer(
            client, model="gpt-6-luna", max_retries=0, prompt_caching=False
        )
        call = _run(analyzer, _conversation(15))
        system_msg, user_msg = call["messages"]
        assert isinstance(system_msg["content"], str)
        assert isinstance(user_msg["content"], str)
        assert "prompt_cache_options" not in call

    def test_caching_enabled_explicit_mode_zero_breakpoints(self):
        """The Exposure static prefix is below the provider's 1,024-token
        minimum cacheable length: explicit mode with no breakpoints, so the
        provider performs no cache writes."""
        client = _MockClient()
        analyzer = ExposureAnalyzer(
            client, model="gpt-6-luna", max_retries=0, prompt_caching=True
        )
        call = _run(analyzer, _conversation(15))
        system_msg, user_msg = call["messages"]
        assert isinstance(system_msg["content"], str)
        assert isinstance(user_msg["content"], str)
        assert call["prompt_cache_options"] == {"mode": "explicit"}


def _embedded_input() -> str:
    return json.dumps(
        {
            "context": {"chat_type": "group", "timezone": "Asia/Jerusalem"},
            "messages": [
                {"id": f"m{i}", "sender": "other", "text": f"Message {i}"}
                for i in range(1, 6)
            ],
            "window": {
                "start": "2026-11-29T00:00:00+00:00",
                "end": "2026-11-29T12:00:00+00:00",
            },
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )


_JUDGE_POLICY = "Production analyzer policy text. " * 12


def _judge_request() -> str:
    return _serialize_judge_request(
        serialized_input=_embedded_input(),
        analyzer_output={"parent_should_know": False, "evidence_message_ids": ["m5"]},
        analyzer_policy=_JUDGE_POLICY,
    )


def _judge(**kwargs: Any) -> GuardJudge:
    defaults: dict[str, Any] = {
        "guard_type": "security",
        "client": _MockClient(),
        "provider": "openai",
        "model": "gpt-6-luna",
        "max_retries": 0,
    }
    defaults.update(kwargs)
    return GuardJudge(**defaults)


def _judge_call(judge: GuardJudge) -> dict[str, Any]:
    try:
        asyncio.run(
            judge._call(
                _embedded_input(),
                {"parent_should_know": False, "evidence_message_ids": ["m5"]},
                _JUDGE_POLICY,
            )
        )
    except (RuntimeError, ValueError):
        pass
    client = judge._client
    return client.chat.completions.calls[0]


class TestGuardJudgeStaticPrefix:
    def test_caching_disabled_sends_plain_string(self):
        judge = _judge(prompt_caching=False)
        call = _judge_call(judge)
        assert isinstance(call["messages"][1]["content"], str)
        assert "prompt_cache_options" not in call

    def test_caching_enabled_splits_after_analyzer_policy(self):
        judge = _judge(prompt_caching=True)
        call = _judge_call(judge)
        user_content = call["messages"][1]["content"]
        assert isinstance(user_content, list)
        assert len(user_content) == 2
        first, second = user_content
        assert first["prompt_cache_breakpoint"] == {"mode": "explicit"}
        assert "prompt_cache_breakpoint" not in second
        assert first["text"].endswith(',"production_analyzer_input":"')
        assert not second["text"].endswith(',"production_analyzer_input":"')
        assert call["prompt_cache_options"] == {"mode": "explicit"}

    def test_blocks_concatenate_byte_for_byte(self):
        request = _judge_request()
        blocks = _judge_static_prefix_blocks(request)
        assert blocks is not None
        assert "".join(block["text"] for block in blocks) == request

    def test_breakpoint_ends_exactly_at_embedded_input_start(self):
        request = _judge_request()
        blocks = _judge_static_prefix_blocks(request)
        assert blocks is not None
        marker = ',"production_analyzer_input":"'
        expected_split = request.find(marker) + len(marker)
        assert len(blocks[0]["text"]) == expected_split

    def test_marker_only_matches_at_top_level(self):
        """The marker cannot occur inside the escaped embedded string, so
        the split always lands at the top-level key boundary."""
        request = _judge_request()
        assert request.count(',"production_analyzer_input":"') == 1

    def test_missing_marker_returns_none(self):
        assert _judge_static_prefix_blocks("not a judge request") is None

    def test_exposure_judge_uses_same_split(self):
        judge = _judge(guard_type="exposure", prompt_caching=True)
        call = _judge_call(judge)
        user_content = call["messages"][1]["content"]
        assert isinstance(user_content, list)
        assert len(user_content) == 2
        assert user_content[0]["prompt_cache_breakpoint"] == {"mode": "explicit"}

    def test_cached_request_renders_identical_prompt(self):
        off = _judge(prompt_caching=False)
        on = _judge(prompt_caching=True)
        off_call = _judge_call(off)
        on_call = _judge_call(on)
        off_content = off_call["messages"][1]["content"]
        on_content = on_call["messages"][1]["content"]
        if isinstance(on_content, list):
            on_content = "".join(block["text"] for block in on_content)
        assert on_content == off_content


class TestDefaults:
    def test_default_flag_is_disabled(self):
        client = _MockClient()
        analyzer = SimpleSafetyAnalyzer(client, model="gpt-6-luna")
        assert analyzer._prompt_caching is False

        exposure = ExposureAnalyzer(client, model="gpt-6-luna")
        assert exposure._prompt_caching is False

        judge = _judge()
        assert judge._prompt_caching is False
