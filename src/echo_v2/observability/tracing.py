"""Development-only LangSmith tracing helpers.

Runtime tracing decorators and OpenAI wrapping are enabled only when both
``ECHO_ENVIRONMENT`` is a non-production environment and the two explicit
LangSmith development flags are enabled. Production evaluation cases use the
separate event publisher rather than automatic trace propagation.
"""

from __future__ import annotations

import os
from collections.abc import Callable
from typing import Any, ParamSpec, TypeVar, cast

from langsmith import Client
from langsmith import traceable as _traceable

__all__ = ["dev_traceable", "dev_tracing_enabled", "tracing_client"]

_P = ParamSpec("_P")
_R = TypeVar("_R")
_ALLOWED_DEV_ENVIRONMENTS = frozenset({"development", "test", "evaluation"})


def _enabled_env(name: str, *, default: bool = False) -> bool:
    return os.environ.get(name, str(default)).strip().lower() in {"1", "true", "yes"}


def dev_tracing_enabled() -> bool:
    return (
        os.environ.get("ECHO_ENVIRONMENT", "production").strip().lower()
        in _ALLOWED_DEV_ENVIRONMENTS
        and _enabled_env("LANGSMITH_DEV_TRACING_ENABLED")
        and _enabled_env("LANGSMITH_TRACING")
    )


def dev_traceable(
    *args: Any, **kwargs: Any
) -> Callable[[Callable[_P, _R]], Callable[_P, _R]]:
    """Apply LangSmith tracing only in explicitly opted-in non-production runs."""
    decorator = _traceable(*args, **kwargs) if dev_tracing_enabled() else None

    def decorate(function: Callable[_P, _R]) -> Callable[_P, _R]:
        if decorator is None:
            return function
        return cast(Callable[_P, _R], decorator(function))

    return decorate


tracing_client = Client(
    hide_inputs=_enabled_env("LANGSMITH_HIDE_INPUTS", default=True),
    hide_outputs=_enabled_env("LANGSMITH_HIDE_OUTPUTS", default=True),
)
