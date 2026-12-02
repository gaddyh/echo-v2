from __future__ import annotations

import asyncio
from typing import Any

import pytest

from echo_v2.observability import tracing


def test_production_flags_never_install_trace_decorator(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ECHO_ENVIRONMENT", "production")
    monkeypatch.setenv("LANGSMITH_TRACING", "true")
    monkeypatch.setenv("LANGSMITH_DEV_TRACING_ENABLED", "true")

    def unexpected_traceable(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("production must not install LangSmith tracing")

    monkeypatch.setattr(tracing, "_traceable", unexpected_traceable)

    @tracing.dev_traceable(name="test.production")
    async def operation() -> str:
        return "done"

    assert asyncio.run(operation()) == "done"


def test_production_openai_client_is_not_wrapped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import MagicMock

    monkeypatch.setenv("ECHO_ENVIRONMENT", "production")
    monkeypatch.setenv("LANGSMITH_TRACING", "true")
    monkeypatch.setenv("LANGSMITH_DEV_TRACING_ENABLED", "true")
    raw_client = MagicMock(name="raw-openai")
    monkeypatch.setattr("openai.AsyncOpenAI", lambda **kwargs: raw_client)

    from echo_v2.app.main import _build_openai_client

    client, raw = _build_openai_client()
    assert client is raw_client
    assert raw is raw_client


def test_dev_tracing_requires_both_explicit_flags(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ECHO_ENVIRONMENT", "development")
    monkeypatch.setenv("LANGSMITH_TRACING", "true")
    monkeypatch.setenv("LANGSMITH_DEV_TRACING_ENABLED", "false")
    assert not tracing.dev_tracing_enabled()


def test_dev_tracing_is_available_with_explicit_opt_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ECHO_ENVIRONMENT", "evaluation")
    monkeypatch.setenv("LANGSMITH_TRACING", "true")
    monkeypatch.setenv("LANGSMITH_DEV_TRACING_ENABLED", "true")
    calls: list[str] = []

    def fake_traceable(*args: Any, **kwargs: Any) -> Any:
        def decorate(function: Any) -> Any:
            async def wrapped(*call_args: Any, **call_kwargs: Any) -> Any:
                calls.append(str(kwargs["name"]))
                return await function(*call_args, **call_kwargs)

            return wrapped

        return decorate

    monkeypatch.setattr(tracing, "_traceable", fake_traceable)

    @tracing.dev_traceable(name="test.evaluation")
    async def operation() -> str:
        return "evaluated"

    assert asyncio.run(operation()) == "evaluated"
    assert calls == ["test.evaluation"]
