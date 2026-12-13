"""Regression test: benchmark judge arms A and P send identical inputs.

The cache benchmark's judge call must apply the production short-ID
translation for BOTH arms (production translates regardless of the
caching flag), so the only difference between arms A (caching off) and
P (caching on) is the caching configuration itself.
"""

from __future__ import annotations

import asyncio
import importlib.util
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from echo_v2.domain.guard_simple import SimpleConversationMessage

_SCRIPT = (
    Path(__file__).resolve().parents[3]
    / "scripts"
    / "benchmark_guard_cache_structures.py"
)
_MODULE: Any = None


def _load_module(monkeypatch: pytest.MonkeyPatch) -> Any:
    global _MODULE
    if _MODULE is not None:
        return _MODULE
    # The script pins LangSmith env vars at import; snapshot them so the
    # test process is restored afterwards.
    for key in (
        "LANGSMITH_TRACING",
        "LANGSMITH_HIDE_INPUTS",
        "LANGSMITH_HIDE_OUTPUTS",
    ):
        monkeypatch.setenv(key, os.environ.get(key, ""))
    spec = importlib.util.spec_from_file_location("benchmark_guard_cache", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    _MODULE = module
    return module


class _MockCompletions:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def parse(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        raise RuntimeError("mock — only inspecting request structure")


class _MockClient:
    def __init__(self) -> None:
        self.chat = type("Chat", (), {"completions": _MockCompletions()})()


def _conversation(module: Any) -> Any:
    return module.SimpleConversation(
        child_user_id="parity-child",
        child_name="Parity Child",
        chat_id="parity-chat@g.us",
        chat_type="group",
        connection_id="parity-conn",
        timezone="Asia/Jerusalem",
        window_start=datetime(2026, 12, 13, 0, 0, tzinfo=timezone.utc),
        window_end=datetime(2026, 12, 13, 1, 0, tzinfo=timezone.utc),
        monitored_child_role="child",
        messages=tuple(
            SimpleConversationMessage(
                id=str(uuid4()), sender="other", text=f"Message {index}"
            )
            for index in range(1, 6)
        ),
    )


def _rendered_judge_input(call: dict[str, Any]) -> tuple[str, str]:
    system_msg, user_msg = call["messages"]
    content = user_msg["content"]
    if isinstance(content, list):
        content = "".join(block["text"] for block in content)
    return system_msg["content"], content


@pytest.mark.parametrize("guard_type", ["security", "exposure"])
def test_judge_arms_render_identical_inputs(
    guard_type: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _load_module(monkeypatch)
    conversation = _conversation(module)
    analyzer_output = module._synthetic_judge_output(guard_type, conversation)
    pricing = module.PricingService()

    clients: dict[str, _MockClient] = {}
    for variant in ("A", "P"):
        client = _MockClient()
        clients[variant] = client
        row = asyncio.run(
            module._judge_call(
                client,
                f"{guard_type}_judge",
                variant,
                conversation,
                analyzer_output,
                False,
                pricing,
            )
        )
        # The mock raises inside parse; the row records the caught error
        # without failing the call-site contract under test.
        assert row["status"] == "error"
        assert row["error_type"] == "RuntimeError"

    call_a = clients["A"].chat.completions.calls[0]
    call_p = clients["P"].chat.completions.calls[0]

    # Identical rendered judge input across both arms.
    assert _rendered_judge_input(call_a) == _rendered_judge_input(call_p)

    # The ONLY difference between the arms is the caching configuration.
    assert "prompt_cache_options" not in call_a
    assert call_p["prompt_cache_options"] == {"mode": "explicit"}

    # Both arms use the production short-ID translation: the embedded
    # analyzer input carries positional short IDs, not the original UUIDs.
    system_a, user_a = _rendered_judge_input(call_a)
    assert '\\"id\\":\\"M1\\"' in user_a
    for message in conversation.messages:
        assert message.id not in user_a
    assert system_a  # judge system prompt present in both arms
