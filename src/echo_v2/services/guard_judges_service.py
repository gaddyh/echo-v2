"""PostgreSQL-backed, read-only reporting for production Guard judges."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
from typing import Any
from urllib.parse import quote

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

GUARD_JUDGE_PERIODS = {"today", "24h", "7d", "30d"}


@dataclass(frozen=True)
class GuardJudgeRuntimeConfig:
    enabled: bool
    sampling_rate: float
    provider: str
    model: str
    reasoning_effort: str
    timeout_seconds: float
    max_retries: int
    snapshot_retention_days: int
    job_max_attempts: int = 2
    langsmith_max_attempts: int = 3


class GuardJudgesService:
    """Build dashboard metrics from persisted assessments and judge jobs only."""

    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        security: GuardJudgeRuntimeConfig,
        exposure: GuardJudgeRuntimeConfig,
        daily_cost_limit_usd: float | None,
        langsmith_workspace_id: str = "",
        langsmith_project_id: str = "",
    ) -> None:
        self._session_factory = session_factory
        self._config = {"security": security, "exposure": exposure}
        self._daily_cost_limit_usd = daily_cost_limit_usd
        self._langsmith_workspace_id = langsmith_workspace_id
        self._langsmith_project_id = langsmith_project_id

    async def snapshot(
        self,
        *,
        period: str,
        guard_type: str | None = None,
        verdict: str | None = None,
        failure_category: str | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        now = now or datetime.now(timezone.utc)
        if period == "today":
            since = datetime.combine(now.date(), time.min, tzinfo=timezone.utc)
        else:
            since = now - timedelta(
                hours=24 if period == "24h" else 24 * (7 if period == "7d" else 30)
            )
        async with self._session_factory() as session:
            eligible_rows = await self._rows(
                session,
                """
                SELECT 'security' AS guard_type, count(*) AS eligible_count
                FROM guard_simple_assessments WHERE created_at >= :since
                UNION ALL
                SELECT 'exposure' AS guard_type, count(*) AS eligible_count
                FROM guard_exposure_assessments WHERE created_at >= :since
                """,
                {"since": since},
            )
            evaluation_rows = await self._rows(
                session,
                """
                WITH latest AS (
                    SELECT DISTINCT ON (guard_type, assessment_id)
                        guard_type, assessment_id, judge_result, latency_ms,
                        prompt_tokens, completion_tokens, total_tokens, estimated_cost_usd
                    FROM guard_judge_evaluations
                    WHERE created_at >= :since AND judge_result IS NOT NULL
                    ORDER BY guard_type, assessment_id, created_at DESC
                )
                SELECT guard_type,
                    count(*) FILTER (WHERE judge_result IS NOT NULL) AS evaluated_count,
                    count(*) FILTER (WHERE judge_result->>'verdict' = 'correct') AS correct_count,
                    count(*) FILTER (WHERE judge_result->>'verdict' = 'incorrect') AS incorrect_count,
                    count(*) FILTER (WHERE judge_result->>'verdict' = 'uncertain') AS uncertain_count,
                    count(*) FILTER (
                        WHERE judge_result->'failure_categories' ? 'potential_false_negative'
                    ) AS potential_false_negatives,
                    count(*) FILTER (
                        WHERE judge_result->'failure_categories' ? 'potential_false_positive'
                    ) AS potential_false_positives,
                    avg(latency_ms) FILTER (WHERE judge_result IS NOT NULL) AS average_latency_ms,
                    percentile_cont(0.95) WITHIN GROUP (ORDER BY latency_ms)
                        FILTER (WHERE judge_result IS NOT NULL) AS p95_latency_ms,
                    sum(prompt_tokens) FILTER (WHERE judge_result IS NOT NULL) AS prompt_tokens,
                    sum(completion_tokens) FILTER (WHERE judge_result IS NOT NULL) AS completion_tokens,
                    sum(total_tokens) FILTER (WHERE judge_result IS NOT NULL) AS total_tokens,
                    sum(estimated_cost_usd) FILTER (WHERE judge_result IS NOT NULL) AS estimated_cost_usd,
                    count(*) FILTER (
                        WHERE judge_result IS NOT NULL AND estimated_cost_usd IS NULL
                    ) AS unpriced_evaluations
                FROM latest
                GROUP BY guard_type
                """,
                {"since": since},
            )
            verdict_trend_rows = await self._rows(
                session,
                """
                WITH latest AS (
                    SELECT DISTINCT ON (guard_type, assessment_id)
                        updated_at, guard_type, judge_model, analyzer_model,
                        analyzer_prompt_version, analyzer_version, judge_result
                    FROM guard_judge_evaluations
                    WHERE updated_at >= :since AND judge_result IS NOT NULL
                    ORDER BY guard_type, assessment_id, updated_at DESC
                )
                SELECT date_trunc('day', updated_at) AS day, guard_type,
                       judge_model, analyzer_model, analyzer_prompt_version,
                       analyzer_version, judge_result->>'verdict' AS verdict,
                       count(*) AS count
                FROM latest
                GROUP BY 1, guard_type, judge_model, analyzer_model,
                         analyzer_prompt_version, analyzer_version,
                         judge_result->>'verdict'
                ORDER BY day, guard_type, verdict
                """,
                {"since": since},
            )
            category_rows = await self._rows(
                session,
                """
                WITH latest AS (
                    SELECT DISTINCT ON (guard_type, assessment_id)
                        guard_type, assessment_id, judge_result
                    FROM guard_judge_evaluations
                    WHERE created_at >= :since AND judge_result IS NOT NULL
                    ORDER BY guard_type, assessment_id, created_at DESC
                )
                SELECT guard_type, category, count(*) AS count
                FROM latest
                CROSS JOIN LATERAL jsonb_array_elements_text(
                    COALESCE(judge_result->'failure_categories', '[]'::jsonb)
                ) AS failure(category)
                GROUP BY guard_type, category
                ORDER BY guard_type, category
                """,
                {"since": since},
            )
            health_rows = await self._rows(
                session,
                """
                SELECT guard_type,
                    count(*) FILTER (
                        WHERE status IN ('pending', 'queue_pending')
                    ) AS pending_jobs,
                    count(*) FILTER (WHERE status = 'running') AS running_jobs,
                    count(*) FILTER (WHERE status = 'completed') AS completed_jobs,
                    count(*) FILTER (WHERE status = 'failed') AS failed_jobs,
                    count(*) FILTER (WHERE status = 'skipped') AS skipped_jobs,
                    count(*) FILTER (
                        WHERE status = 'pending' AND last_error = 'daily cost limit reached'
                    ) AS budget_deferred_jobs,
                    extract(epoch FROM (now() - min(created_at) FILTER (
                        WHERE status IN ('pending', 'queue_pending')
                    ))) AS oldest_pending_age_seconds,
                    sum(greatest(attempt_count - 1, 0)) AS execution_retries,
                    sum(greatest(queue_attempt_count - 1, 0)) AS langsmith_retries,
                    count(*) FILTER (
                        WHERE status = 'failed' AND judge_result IS NULL
                    ) AS execution_failures,
                    count(*) FILTER (
                        WHERE status = 'failed' AND judge_result IS NOT NULL AND queue_id IS NOT NULL
                    ) AS langsmith_delivery_failures,
                    count(*) FILTER (
                        WHERE status = 'queue_pending' OR (
                            status = 'running' AND judge_result IS NOT NULL AND queue_id IS NOT NULL
                        )
                    ) AS langsmith_delivery_pending,
                    count(*) FILTER (
                        WHERE status = 'completed' AND queue_id IS NOT NULL
                    ) AS langsmith_delivered,
                    count(*) FILTER (
                        WHERE status = 'completed' AND queue_id IS NULL
                    ) AS langsmith_not_required
                FROM guard_judge_evaluations
                WHERE created_at >= :since
                    OR status IN ('pending', 'running', 'queue_pending')
                GROUP BY guard_type
                """,
                {"since": since},
            )
            budget_rows = await self._rows(
                session,
                """
                SELECT guard_type, coalesce(sum(reserved_cost_usd), 0) AS reserved_cost_usd
                FROM guard_judge_evaluations
                WHERE budget_date = :today
                GROUP BY guard_type
                """,
                {"today": now.date()},
            )
            disagreement_rows = await self._disagreements(
                session,
                since=since,
                guard_type=guard_type,
                verdict=verdict,
                failure_category=failure_category,
            )

        eligible = {
            row["guard_type"]: int(row["eligible_count"]) for row in eligible_rows
        }
        evaluations = {row["guard_type"]: row for row in evaluation_rows}
        health = {row["guard_type"]: row for row in health_rows}
        budget = {
            row["guard_type"]: float(row["reserved_cost_usd"]) for row in budget_rows
        }
        categories: dict[str, dict[str, int]] = {"security": {}, "exposure": {}}
        for row in category_rows:
            categories[row["guard_type"]][row["category"]] = int(row["count"])

        guards = {}
        for name in ("security", "exposure"):
            evaluated = evaluations.get(name, {})
            stats = self._counts(evaluated)
            stats["eligible_assessments"] = eligible.get(name, 0)
            stats["evaluated_assessments"] = int(evaluated.get("evaluated_count") or 0)
            stats["evaluation_coverage_percent"] = self._percent(
                stats["evaluated_assessments"], stats["eligible_assessments"]
            )
            stats["failure_categories"] = categories[name]
            operations = self._operations(health.get(name, {}), budget.get(name, 0.0))
            guards[name] = {
                "config": self._config_json(self._config[name]),
                "statistics": stats,
                "operations": operations,
            }

        return {
            "period": period,
            "generated_at": now.isoformat(),
            "daily_cost_limit_usd": self._daily_cost_limit_usd,
            "daily_budget_utilization": {
                "reserved_usd": sum(budget.values()),
                "limit_usd": self._daily_cost_limit_usd,
                "percent": self._percent(
                    sum(budget.values()), self._daily_cost_limit_usd
                ),
            },
            "guards": guards,
            "verdict_trends": verdict_trend_rows,
            "disagreements": disagreement_rows,
        }

    async def _rows(
        self,
        session: AsyncSession,
        statement: str,
        params: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        result = await session.execute(text(statement), params or {})
        return [dict(row) for row in result.mappings().all()]

    async def _disagreements(
        self,
        session: AsyncSession,
        *,
        since: datetime,
        guard_type: str | None,
        verdict: str | None,
        failure_category: str | None,
    ) -> list[dict[str, Any]]:
        rows = await self._rows(
            session,
            """
            WITH latest AS (
                SELECT DISTINCT ON (guard_type, assessment_id)
                    created_at, updated_at, guard_type, assessment_id,
                    judge_result, judge_run_id
                FROM guard_judge_evaluations
                WHERE created_at >= :since AND judge_result IS NOT NULL
                ORDER BY guard_type, assessment_id, created_at DESC
            )
            SELECT j.updated_at AS timestamp, j.guard_type, j.assessment_id,
                CASE WHEN j.guard_type = 'security' THEN
                    CASE a.parent_should_know WHEN true THEN 'yes'
                        WHEN false THEN 'no' ELSE 'uncertain' END
                    ELSE CASE e.significant_exposure WHEN true THEN 'yes'
                        WHEN false THEN 'no' ELSE 'uncertain' END
                END AS analyzer_decision,
                j.judge_result->>'verdict' AS verdict,
                j.judge_result->'failure_categories' AS failure_categories,
                j.judge_run_id
            FROM latest AS j
            LEFT JOIN guard_simple_assessments AS a
                ON j.guard_type = 'security' AND j.assessment_id = a.id
            LEFT JOIN guard_exposure_assessments AS e
                ON j.guard_type = 'exposure' AND j.assessment_id = e.id
            WHERE j.created_at >= :since
                AND j.judge_result->>'verdict' IN ('incorrect', 'uncertain')
                AND (CAST(:guard_type AS text) IS NULL OR j.guard_type = :guard_type)
                AND (CAST(:verdict AS text) IS NULL OR j.judge_result->>'verdict' = :verdict)
                AND (CAST(:failure_category AS text) IS NULL OR
                    j.judge_result->'failure_categories' ? :failure_category)
            ORDER BY j.created_at DESC
            LIMIT 100
            """,
            {
                "since": since,
                "guard_type": guard_type,
                "verdict": verdict,
                "failure_category": failure_category,
            },
        )
        for row in rows:
            row["assessment_id"] = str(row["assessment_id"])
            row["timestamp"] = row["timestamp"].isoformat()
            row["langsmith_url"] = self._langsmith_url(row.pop("judge_run_id"))
        return rows

    def _langsmith_url(self, run_id: str | None) -> str | None:
        if (
            not run_id
            or not self._langsmith_workspace_id
            or not self._langsmith_project_id
        ):
            return None
        workspace = quote(self._langsmith_workspace_id, safe="")
        project = quote(self._langsmith_project_id, safe="")
        run = quote(run_id, safe="")
        return (
            f"https://smith.langchain.com/o/{workspace}/projects/p/{project}"
            f"?peek={run}&peeked_trace={run}"
        )

    @staticmethod
    def _counts(row: dict[str, Any]) -> dict[str, Any]:
        correct = int(row.get("correct_count") or 0)
        incorrect = int(row.get("incorrect_count") or 0)
        uncertain = int(row.get("uncertain_count") or 0)
        denominator = correct + incorrect + uncertain
        return {
            "correct_count": correct,
            "correct_percent": GuardJudgesService._percent(correct, denominator),
            "incorrect_count": incorrect,
            "incorrect_percent": GuardJudgesService._percent(incorrect, denominator),
            "uncertain_count": uncertain,
            "uncertain_percent": GuardJudgesService._percent(uncertain, denominator),
            "potential_false_negatives": int(row.get("potential_false_negatives") or 0),
            "potential_false_positives": int(row.get("potential_false_positives") or 0),
            "average_latency_ms": row.get("average_latency_ms"),
            "p95_latency_ms": row.get("p95_latency_ms"),
            "prompt_tokens": (
                int(row["prompt_tokens"])
                if row.get("prompt_tokens") is not None
                else None
            ),
            "completion_tokens": (
                int(row["completion_tokens"])
                if row.get("completion_tokens") is not None
                else None
            ),
            "total_tokens": (
                int(row["total_tokens"])
                if row.get("total_tokens") is not None
                else None
            ),
            "unpriced_evaluations": int(row.get("unpriced_evaluations") or 0),
            "estimated_cost_usd": (
                float(row["estimated_cost_usd"])
                if row.get("estimated_cost_usd") is not None
                else None
            ),
        }

    @staticmethod
    def _operations(row: dict[str, Any], reserved_cost: float) -> dict[str, Any]:
        names = (
            "pending_jobs",
            "running_jobs",
            "completed_jobs",
            "failed_jobs",
            "skipped_jobs",
            "budget_deferred_jobs",
            "execution_retries",
            "langsmith_retries",
            "execution_failures",
            "langsmith_delivery_failures",
            "langsmith_delivery_pending",
            "langsmith_delivered",
            "langsmith_not_required",
        )
        result: dict[str, Any] = {name: int(row.get(name) or 0) for name in names}
        age = row.get("oldest_pending_age_seconds")
        result["oldest_pending_age_seconds"] = float(age) if age is not None else None
        result["daily_reserved_cost_usd"] = reserved_cost
        return result

    @staticmethod
    def _config_json(config: GuardJudgeRuntimeConfig) -> dict[str, Any]:
        return {
            "enabled": config.enabled,
            "sampling_rate": config.sampling_rate,
            "provider": config.provider,
            "model": config.model,
            "reasoning_effort": config.reasoning_effort,
            "timeout_seconds": config.timeout_seconds,
            "max_retries": config.max_retries,
            "job_max_attempts": config.job_max_attempts,
            "langsmith_max_attempts": config.langsmith_max_attempts,
            "snapshot_retention_days": config.snapshot_retention_days,
        }

    @staticmethod
    def _percent(numerator: float, denominator: float | None) -> float | None:
        if denominator is None or denominator == 0:
            return None
        return round(float(numerator) * 100 / float(denominator), 2)


__all__ = ["GUARD_JUDGE_PERIODS", "GuardJudgeRuntimeConfig", "GuardJudgesService"]
