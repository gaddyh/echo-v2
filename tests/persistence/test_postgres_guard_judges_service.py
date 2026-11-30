from __future__ import annotations

from datetime import datetime, timezone

import pytest

from echo_v2.services.guard_judges_service import (
    GuardJudgeRuntimeConfig,
    GuardJudgesService,
)

pytestmark = pytest.mark.asyncio


def _runtime(enabled: bool) -> GuardJudgeRuntimeConfig:
    return GuardJudgeRuntimeConfig(
        enabled=enabled,
        sampling_rate=0.0,
        provider="openai",
        model="gpt-5.4",
        reasoning_effort="medium",
        timeout_seconds=60,
        max_retries=1,
        snapshot_retention_days=30,
    )


async def test_postgres_dashboard_aggregates_empty_judge_tables_without_langsmith(
    session_factory, clean_db
) -> None:
    service = GuardJudgesService(
        session_factory=session_factory,
        security=_runtime(enabled=False),
        exposure=_runtime(enabled=False),
        daily_cost_limit_usd=10.0,
    )

    result = await service.snapshot(
        period="24h", now=datetime(2026, 11, 30, 12, tzinfo=timezone.utc)
    )

    assert result["guards"]["security"]["statistics"]["eligible_assessments"] == 0
    assert result["guards"]["security"]["statistics"]["correct_percent"] is None
    assert result["guards"]["exposure"]["statistics"]["evaluated_assessments"] == 0
    assert result["guards"]["security"]["operations"]["pending_jobs"] == 0
    assert result["disagreements"] == []
