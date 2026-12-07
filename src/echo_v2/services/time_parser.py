"""Time expression parsing for the scheduling flow.

Two-layer strategy:
1. **Regex parser** (:func:`parse_time_expression`) — handles common
   patterns (``ב-8``, ``מחר ב-8``, ``20:00``, ``8pm``, ``בעוד שעה``,
   day names, explicit datetimes). Free, instant, no external dependency.
2. **LLM fallback** (:class:`LLMTimeParser`) — handles the long tail of
   natural Hebrew/English expressions the regex can't match. Uses the
   OpenAI API with a structured-output prompt.

:class:`CombinedTimeParser` tries regex first; if it raises
:class:`TimeParseError`, falls back to the LLM. If the LLM also fails,
the error propagates and the flow service asks the user to rephrase.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable
from uuid import uuid4

from echo_v2.domain.ai_usage_event import AiUsageStatus, AiUsageType
from echo_v2.services.time_parser_regex import TimeParseError, parse_time_expression

if TYPE_CHECKING:
    from echo_v2.services.reporting.ai_usage_recorder import AiUsageRecorder

__all__ = [
    "CombinedTimeParser",
    "LLMTimeParser",
    "TimeParseError",
    "TimeParser",
]

_logger = logging.getLogger("echo_v2.services.time_parser")


@runtime_checkable
class TimeParser(Protocol):
    """Parse a time expression into a timezone-aware UTC datetime."""

    async def parse(
        self,
        text: str,
        *,
        user_timezone: str,
        now_utc: datetime | None = None,
    ) -> datetime: ...


class LLMTimeParser:
    """LLM-based time expression parser using the OpenAI API.

    The prompt gives the LLM the user's timezone, the current UTC time,
    and the expression. It must return a JSON object with a single
    ``utc_datetime`` field in ISO 8601 format. The parser validates the
    output and raises :class:`TimeParseError` on any problem.

    The OpenAI client is injected (not created per-call) so it can be
    wrapped with ``langsmith.wrappers.wrap_openai`` for automatic tracing.

    Args:
        client: An OpenAI-compatible async client (e.g.
            ``wrap_openai(AsyncOpenAI(...))``).
        model: Model name. Default ``gpt-4.1``.
    """

    SYSTEM_PROMPT = (
        "You are a time expression parser. Given a natural-language time "
        "expression (Hebrew or English), the user's IANA timezone, and the "
        "current UTC time, output the resolved time as a UTC datetime.\n\n"
        "Rules:\n"
        "- The output must be in the future relative to now_utc.\n"
        "- If the expression refers to a time today that has already passed, "
        "interpret it as tomorrow.\n"
        '- Return ONLY a JSON object: {"utc_datetime": "<ISO 8601 UTC>"}\n'
        "- The datetime must end with 'Z' or '+00:00' to indicate UTC.\n"
        "- Do not include any explanation, only the JSON object.\n"
    )

    def __init__(
        self,
        client: Any,
        model: str = "gpt-4.1",
        recorder: AiUsageRecorder | None = None,
    ) -> None:
        self._client = client
        self._model = model
        # GPT-5+ reasoning models only support the default temperature (1)
        # and consume completion tokens for reasoning, so they need a larger
        # budget than the 100 tokens that suffice for gpt-4.x.
        self._is_reasoning_model = model.startswith(("gpt-5", "gpt-6", "o"))
        self._recorder = recorder

    async def parse(
        self,
        text: str,
        *,
        user_timezone: str,
        now_utc: datetime | None = None,
    ) -> datetime:
        now = now_utc or datetime.now(timezone.utc)
        user_msg = (
            f'Expression: "{text}"\n'
            f"User timezone: {user_timezone}\n"
            f"Now (UTC): {now.isoformat()}"
        )

        request_kwargs: dict[str, Any] = {
            "model": self._model,
            "messages": [
                {"role": "system", "content": self.SYSTEM_PROMPT},
                {"role": "user", "content": user_msg},
            ],
        }
        if self._is_reasoning_model:
            # Default temperature only; leave room for reasoning tokens.
            request_kwargs["max_completion_tokens"] = 1000
        else:
            request_kwargs["temperature"] = 0
            request_kwargs["max_completion_tokens"] = 100

        invocation_id = uuid4()
        try:
            response = await self._client.chat.completions.create(**request_kwargs)
        except Exception as exc:
            _logger.warning("LLM time parser API error: %s", exc)
            await self._record_usage(
                status=AiUsageStatus.ERROR,
                invocation_id=invocation_id,
                error_type=type(exc).__name__,
            )
            raise TimeParseError(f"LLM time parser request failed: {exc}") from exc

        usage = getattr(response, "usage", None)
        await self._record_usage(
            status=AiUsageStatus.SUCCESS,
            invocation_id=invocation_id,
            usage=usage,
        )
        raw_output = response.choices[0].message.content or ""
        return _parse_llm_output(raw_output, now)

    async def _record_usage(
        self,
        *,
        status: str,
        invocation_id: Any,
        usage: Any = None,
        error_type: str | None = None,
    ) -> None:
        """Record one billable provider attempt. Best-effort."""
        if self._recorder is None:
            return
        from echo_v2.services.reporting.ai_usage_recorder import (
            UsageContext,
            UsagePayload,
            extract_cache_usage,
        )

        def _uv(field: str) -> int | None:
            value = getattr(usage, field, None) if usage is not None else None
            return value if isinstance(value, int) else None

        cached_tokens, cache_details = extract_cache_usage(usage)
        context = UsageContext(
            operation="time_parser",
            provider="openai",
            model=self._model,
        )
        payload = UsagePayload(
            usage_type=AiUsageType.TOKENS,
            status=status,
            prompt_tokens=_uv("prompt_tokens"),
            completion_tokens=_uv("completion_tokens"),
            cached_tokens=cached_tokens,
            total_tokens=_uv("total_tokens"),
            usage_details=cache_details,
            invocation_id=invocation_id,
            error_type=error_type if status == AiUsageStatus.ERROR else None,
        )
        await self._recorder.record(context, payload)


class CombinedTimeParser:
    """Regex-first, LLM-fallback time parser.

    Tries the deterministic regex parser first (free, instant). If it
    can't parse the expression, falls back to the LLM parser. If both
    fail, raises :class:`TimeParseError`.
    """

    def __init__(self, llm_parser: LLMTimeParser | None = None) -> None:
        self._llm = llm_parser

    async def parse(
        self,
        text: str,
        *,
        user_timezone: str,
        now_utc: datetime | None = None,
    ) -> datetime:
        # Layer 1: regex (synchronous, instant, free).
        try:
            return parse_time_expression(
                text, user_timezone=user_timezone, now_utc=now_utc
            )
        except TimeParseError:
            pass  # Fall through to LLM.

        # Layer 2: LLM fallback.
        if self._llm is None:
            raise TimeParseError(
                f"could not parse time expression {text!r} "
                "(regex failed, no LLM fallback configured)"
            )

        _logger.info("regex parser failed, falling back to LLM")
        return await self._llm.parse(text, user_timezone=user_timezone, now_utc=now_utc)


def _parse_llm_output(raw: str, now: datetime) -> datetime:
    """Parse and validate the LLM's JSON output."""
    raw = raw.strip()
    # Strip markdown code fences if present.
    if raw.startswith("```"):
        raw = raw.split("\n", 1)[-1] if "\n" in raw else raw[3:]
        raw = raw.removesuffix("```")
        raw = raw.strip()

    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise TimeParseError(f"LLM output is not valid JSON: {raw!r}") from exc

    if not isinstance(data, dict) or "utc_datetime" not in data:
        raise TimeParseError(f"LLM output missing 'utc_datetime' key: {raw!r}")

    dt_str = str(data["utc_datetime"])
    # Normalize 'Z' suffix to '+00:00' for fromisoformat.
    if dt_str.endswith("Z"):
        dt_str = dt_str[:-1] + "+00:00"

    try:
        parsed = datetime.fromisoformat(dt_str)
    except ValueError as exc:
        raise TimeParseError(f"LLM output has invalid datetime: {dt_str!r}") from exc

    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)

    if parsed <= now:
        raise TimeParseError(
            f"LLM returned a past time: {parsed.isoformat()} (now={now.isoformat()})"
        )

    return parsed.astimezone(timezone.utc)
