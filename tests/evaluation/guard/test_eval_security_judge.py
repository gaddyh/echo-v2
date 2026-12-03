"""Security Judge evaluation — real LLM, fully isolated.

Evaluates only the Security GuardJudge on cases generated from the
canonical Gold. Never invokes the Exposure judge, analyzers, or the
Incident Matcher. Excluded from ordinary pytest/CI runs via the
``eval_security_judge`` and ``eval_guard`` markers.
"""

from __future__ import annotations

import os

import pytest

from tests.evaluation.guard.judge_eval_runner import run_judge_evaluation

pytestmark = [
    pytest.mark.eval_guard,
    pytest.mark.eval_security_judge,
    pytest.mark.skipif(
        not os.environ.get("OPENAI_API_KEY"),
        reason="OPENAI_API_KEY not set — eval requires real API access",
    ),
]


async def test_security_judge_gold() -> None:
    await run_judge_evaluation("security")
