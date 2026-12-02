"""LLM-as-judge evaluator for WaitingForMe analysis results.

After each analysis run, an LLM judge evaluates whether the decision was
correct given the conversation. The score is stored as LangSmith feedback
on the ``wfm.analysis`` run, visible in the dashboard.

The judge uses a cheaper model (gpt-4.1-mini by default) and runs as a
child trace under ``wfm.analysis`` so it appears in the trace tree.

Score semantics:
- ``1.0`` = decision is correct
- ``0.0`` = decision is wrong
- ``0.5`` = uncertain / hard to judge

The judge also returns a short explanation stored as the feedback comment.
"""

from __future__ import annotations

import json
import logging
import math
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal, Protocol
from uuid import uuid4

from echo_v2.domain.ai_usage_event import AiUsageStatus, AiUsageType
from echo_v2.domain.waiting_for_me import WaitingForMeResult
from echo_v2.observability.tracing import dev_traceable as traceable
from echo_v2.observability.tracing import tracing_client

if TYPE_CHECKING:
    from echo_v2.services.chat_analysis_worker import ConversationInput
    from echo_v2.services.reporting.ai_usage_recorder import AiUsageRecorder

__all__ = ["AnalysisJudge", "ChatCompletionClient", "JudgeResult"]

_logger = logging.getLogger("echo_v2.services.analysis_judge")
ANALYSIS_JUDGE_PROMPT_VERSION = "wfm-judge-v1"


class ChatCompletionClient(Protocol):
    chat: Any


_JUDGE_SYSTEM_PROMPT = """\
You are an expert judge evaluating whether a conversation analysis was correct.

You will receive:
1. A WhatsApp conversation between "me" (the user) and "them" (the other person).
2. The analyzer's decision: waiting_for_me, not_waiting_for_me, or uncertain.
3. The analyzer's confidence and reason.

Your job: Was the analyzer's decision correct?

## Core principle: actionability, not just reply expectation

A reply can be conversationally expected without being an actionable \
responsibility. The question is not merely "does this message expect a \
reply?" but "does this create an actionable interpersonal responsibility \
worth tracking?"

A question from "them" does NOT automatically make it waiting_for_me. \
A question is actionable only if at least one is true:
1. The answer is needed for a concrete decision or next action.
2. The user is being asked to perform, confirm, choose, provide, send, \
call, attend, or decide something.
3. The other person is meaningfully blocked until the user responds.
4. There is an existing commitment or obligation that the question \
advances.

Pure social conversation is NOT an actionable responsibility:
- "מה שלומך?" → not_waiting_for_me (social greeting, no action depends on it)
- "איך היה הטיול?" → not_waiting_for_me (social catch-up, answering is \
polite not required)
- "מה מצבו של אבא?" → not_waiting_for_me (status check, no stated \
decision blocked on it)

But the same question WITH a dependency IS actionable:
- "מה מצבו של אבא? עדכן אותי, אני צריך להחליט אם לנסוע" → waiting_for_me \
(the answer is needed for a concrete decision)

Short or informal questions can still be actionable:
- "מאשר?" → waiting_for_me (sender needs confirmation to proceed)
- "את רוצה את מוטי?" → waiting_for_me (sender is blocked on the choice)

Tone and length do not determine actionability. The dependency on the \
answer does.

## Definitions

- "waiting_for_me": There is an actionable interpersonal responsibility \
where the user owes a reply or action now. This includes:
  * A direct request, question, or expectation from "them" that creates a \
concrete dependency or blocks the other person.
  * A commitment "me" made ("I'll send it tomorrow", "I'll come soon") that \
hasn't been fulfilled yet.
  * Any open actionable obligation where "me" needs to act next.
- "not_waiting_for_me": No actionable responsibility, or the ball is NOT \
in the user's court. The conversation is closed, social, optional, or the \
other person needs to act next.
- "uncertain": Not enough readable information to determine whether a \
responsibility exists (e.g. media-only messages, unreadable content, \
ambiguous forwarded fragments).

## Evaluation criteria

Evaluate based on the full conversation, not just the last message. \
Consider:
- Is there an unanswered actionable question from "them" (not just a \
social question)?
- Did "me" make a commitment that hasn't been fulfilled or acknowledged?
- Did "me" already respond to the last actionable request from "them"?
- Is there a closing acknowledgment ("thanks", "got it") that resolves the \
thread?
- If all messages are from "me", is there a self-commitment that's still \
open?
- Is the decision consistent with the conversation flow?
- For ambiguous/media-only content: absence of readable evidence is NOT \
evidence that no responsibility exists — uncertain may be more appropriate \
than not_waiting_for_me.

Return ONLY a JSON object:
{"score": <0.0, 0.5, or 1.0>, "explanation": "<one short sentence>"}

Scoring:
- 1.0 = The decision is clearly correct.
- 0.5 = The decision is debatable or the conversation is genuinely ambiguous.
- 0.0 = The decision is clearly wrong.
"""


@dataclass
class JudgeResult:
    """The judge's evaluation of an analysis result."""

    score: float
    explanation: str
    run_id: str | None = None
    run_start_time: str | None = None
    status: Literal["success", "failed", "invalid"] = "success"
    model: str | None = None
    prompt_version: str | None = None


class AnalysisJudge:
    """LLM-as-judge that evaluates WaitingForMe analysis decisions.

    Args:
        client: An OpenAI-compatible chat completion client.
        model: The model to use for judging. Default ``gpt-4.1-mini``.
    """

    def __init__(
        self,
        client: ChatCompletionClient,
        model: str = "gpt-5.4",
        recorder: AiUsageRecorder | None = None,
    ) -> None:
        self._client = client
        self._model = model
        self._recorder = recorder

    @traceable(
        name="wfm.judge",
        client=tracing_client,
    )
    async def judge(
        self,
        conversation: ConversationInput,
        result: WaitingForMeResult,
    ) -> JudgeResult:
        """Evaluate whether the analysis decision was correct.

        Returns a :class:`JudgeResult` with a score (0-1) and explanation.
        """
        from langsmith.run_helpers import get_current_run_tree

        run_tree = get_current_run_tree()
        run_id = str(run_tree.id) if run_tree is not None else None
        run_start_time = (
            run_tree.start_time.isoformat() if run_tree is not None else None
        )

        transcript = _build_transcript(conversation)
        user_msg = (
            f"Conversation:\n{transcript}\n\n"
            f"Analyzer decision: {result.decision.value}\n"
            f"Analyzer confidence: {result.confidence}\n"
            f"Analyzer reason: {result.reason or '(none)'}\n\n"
            f"Was this decision correct? Return JSON only."
        )

        invocation_id = uuid4()
        try:
            response = await self._client.chat.completions.create(
                model=self._model,
                messages=[
                    {"role": "system", "content": _JUDGE_SYSTEM_PROMPT},
                    {"role": "user", "content": user_msg},
                ],
                temperature=0,
                max_completion_tokens=200,
            )
        except Exception as exc:  # noqa: BLE001 - judge errors must not crash the worker
            _logger.warning("judge LLM call failed: %s", exc)
            await self._record_usage(
                status=AiUsageStatus.ERROR,
                invocation_id=invocation_id,
                error_type=type(exc).__name__,
            )
            return JudgeResult(
                score=0.5,
                explanation=f"judge error: {exc}",
                run_id=run_id,
                run_start_time=run_start_time,
                status="failed",
                model=self._model,
                prompt_version=ANALYSIS_JUDGE_PROMPT_VERSION,
            )

        usage = getattr(response, "usage", None)
        await self._record_usage(
            status=AiUsageStatus.SUCCESS,
            invocation_id=invocation_id,
            usage=usage,
        )

        raw = response.choices[0].message.content or ""
        parsed = _parse_judge_output(raw)
        parsed.run_id = run_id
        parsed.run_start_time = run_start_time
        parsed.model = self._model
        parsed.prompt_version = ANALYSIS_JUDGE_PROMPT_VERSION
        return parsed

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
        )

        def _uv(field: str) -> int | None:
            value = getattr(usage, field, None) if usage is not None else None
            return value if isinstance(value, int) else None

        context = UsageContext(
            operation="analysis_judge",
            provider="openai",
            model=self._model,
        )
        payload = UsagePayload(
            usage_type=AiUsageType.TOKENS,
            status=status,
            prompt_tokens=_uv("prompt_tokens"),
            completion_tokens=_uv("completion_tokens"),
            total_tokens=_uv("total_tokens"),
            invocation_id=invocation_id,
            error_type=error_type if status == AiUsageStatus.ERROR else None,
        )
        await self._recorder.record(context, payload)


def _build_transcript(conversation: ConversationInput) -> str:
    """Render the conversation as a readable transcript for the judge."""
    lines: list[str] = []
    for direction, text, timestamp in conversation.messages:
        label = "them" if direction == "inbound" else "me"
        ts = timestamp.strftime("%Y-%m-%d %H:%M")
        lines.append(f"[{ts}] {label}: {text}")
    return "\n".join(lines)


def _parse_judge_output(raw: str) -> JudgeResult:
    """Parse the judge's JSON output."""
    raw = raw.strip()
    if raw.startswith("```"):
        raw = raw.split("\n", 1)[-1] if "\n" in raw else raw[3:]
        raw = raw.removesuffix("```").strip()

    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        _logger.warning("judge output not valid JSON: %r", raw)
        return JudgeResult(
            score=0.5, explanation="judge output parse error", status="invalid"
        )

    score = data.get("score")
    if score is None:
        return JudgeResult(
            score=0.5, explanation="judge output missing score", status="invalid"
        )

    status: Literal["success", "invalid"] = "success"
    try:
        score = float(score)
    except (TypeError, ValueError):
        score = 0.5
        status = "invalid"
    else:
        if not math.isfinite(score):
            score = 0.5
            status = "invalid"

    # Clamp to allowed values.
    if score >= 0.75:
        score = 1.0
    elif score <= 0.25:
        score = 0.0
    else:
        score = 0.5

    explanation = str(data.get("explanation", ""))
    return JudgeResult(score=score, explanation=explanation, status=status)
