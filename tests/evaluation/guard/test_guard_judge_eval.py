"""Opt-in real-provider evaluation of the Security and Exposure LLM judges."""

from __future__ import annotations

import os
from typing import Any

import pytest

from echo_v2.services.guard_judge import GuardJudge
from tests.evaluation.guard.guard_judge_eval_cases import (
    generate_exposure_judge_cases,
    generate_security_judge_cases,
    select_judge_cases,
)
from tests.evaluation.guard.guard_judge_eval_harness import run_real_judge_evaluation

pytestmark = pytest.mark.eval_guard


def _configured_judge(guard_type: str) -> tuple[GuardJudge, Any, str, str, str | None]:
    provider = os.environ.get("GUARD_JUDGE_PROVIDER", "openai").strip().lower()
    default_model = "gpt-5.4" if provider == "openai" else "gemini-3.5-flash-lite"
    guard_prefix = "SECURITY" if guard_type == "security" else "EXPOSURE"
    model = (
        os.environ.get(f"GUARD_{guard_prefix}_JUDGE_MODEL")
        or os.environ.get("GUARD_JUDGE_EVAL_MODEL")
        or default_model
    )
    reasoning_effort = (
        os.environ.get(f"GUARD_{guard_prefix}_JUDGE_REASONING_EFFORT")
        or os.environ.get("GUARD_JUDGE_EVAL_REASONING_EFFORT")
        or "medium"
    )
    if provider == "openai":
        api_key = os.environ.get("OPENAI_API_KEY")
        if not api_key:
            pytest.skip("OPENAI_API_KEY is required for real judge evaluation")
        from openai import AsyncOpenAI

        client = AsyncOpenAI(api_key=api_key)
        close = client.close
    elif provider == "google":
        api_key = os.environ.get("GUARD_JUDGE_API_KEY") or os.environ.get(
            "GEMINI_API_KEY"
        )
        if not api_key:
            pytest.skip("GUARD_JUDGE_API_KEY or GEMINI_API_KEY is required")
        from google import genai

        client = genai.Client(api_key=api_key)
        close = client.aio.aclose
    else:
        pytest.fail(f"Unsupported GUARD_JUDGE_PROVIDER={provider!r}")
    judge = GuardJudge(
        guard_type=guard_type,
        client=client,
        provider=provider,
        model=model,
        reasoning_effort=reasoning_effort,
        max_retries=int(os.environ.get("GUARD_JUDGE_MAX_RETRIES", "1")),
        timeout_seconds=float(os.environ.get("GUARD_JUDGE_TIMEOUT_SECONDS", "60")),
    )
    return judge, close, provider, model, reasoning_effort


async def _run(guard_type: str) -> None:
    cases = (
        generate_security_judge_cases()
        if guard_type == "security"
        else generate_exposure_judge_cases()
    )
    if not cases:
        pytest.fail(f"No judge evaluation cases generated for {guard_type}")
    generated_case_count = len(cases)
    requested_limit = os.environ.get("GUARD_JUDGE_EVAL_CASE_LIMIT")
    if requested_limit:
        cases = select_judge_cases(cases, int(requested_limit))
    judge, close, provider, model, reasoning_effort = _configured_judge(guard_type)
    try:
        report = await run_real_judge_evaluation(
            cases,
            judge,
            provider=provider,
            model=model,
            reasoning_effort=reasoning_effort,
            session_id=os.environ.get("LANGSMITH_PROJECT_ID") or None,
            generated_case_count=generated_case_count,
        )
    finally:
        await close()
    if report["failed_cases"] and not _report_only():
        pytest.fail(
            f"{guard_type} judge evaluation had {len(report['failed_cases'])} failed "
            "cases; see the JSON report printed above and saved under "
            "tests/evaluation/results/"
        )


def _report_only() -> bool:
    return os.environ.get("GUARD_JUDGE_EVAL_REPORT_ONLY", "0").lower() in {
        "1",
        "true",
        "yes",
    }


async def test_security_judge_real_llm_eval() -> None:
    await _run("security")


async def test_exposure_judge_real_llm_eval() -> None:
    await _run("exposure")
