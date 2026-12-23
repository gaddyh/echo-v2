"""PostgreSQL-backed, read-only reporting for production Guard judges."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
from typing import Any
from urllib.parse import quote
from uuid import UUID

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from echo_v2.evals.feedback_candidates import validate_explicit_ground_truth
from echo_v2.persistence.orm import (
    GuardJudgeEvaluationRow,
    GuardJudgeReviewEventRow,
)

# "all" aggregates every retained evaluation snapshot; the per-guard
# snapshot_retention_days still caps how far back any matrix can reach.
GUARD_JUDGE_PERIODS = {"today", "24h", "7d", "30d", "all"}
_MATRIX_DECISIONS = ("true", "false")
_EXCLUSION_DECISION_ORDER = ("true", "false", "null")
_BINARY_ANALYZER_VERSION = "2026-12-10.1"
GUARD_JUDGE_EXCLUSION_REASONS = (
    "execution_failure",
    "judgment_skipped",
    "judgment_pending",
    "judgment_not_completed",
    "missing_assessment",
    "analyzer_operational_null",
    "analyzer_unclassified_null",
    "judge_null_correction",
    "judge_uncertain_no_correction",
    "judge_incorrect_no_correction",
)
_EXCLUSION_REASONS = GUARD_JUDGE_EXCLUSION_REASONS
# The Cognitive Judge's situation-level population is isolated from the
# binary matrices: three decision outcomes (alert / no_alert / review —
# review is a first-class analyzer outcome, never an excluded null), and
# only technical/operational exclusions. Semantic-uncertainty situations
# (analyzer decision 'review') are judged and counted.
_COGNITIVE_MATRIX_DECISIONS = ("alert", "no_alert", "review")
GUARD_COGNITIVE_JUDGE_EXCLUSION_REASONS = (
    "execution_failure",
    "judgment_skipped",
    "judgment_pending",
    "missing_assessment",
    "judge_incomplete_result",
)
_POPULATION_BASIS = "latest_judge_evaluation_per_assessment"
# The candidate/classification/exclusion pipeline below is shared by the
# agreement-matrix population (latest judgment per assessment — the
# DISTINCT ON variant) and the stratified review-sampling sweep (every
# judged evaluation — the no-DISTINCT-ON variant). Keeping one copy of
# the classification rules means the sampling frame can never drift from
# the matrix eligibility semantics.
_CANDIDATE_COLUMNS = """        j.id, j.assessment_id, j.guard_type, j.created_at, j.updated_at,
        j.status, j.analyzer_model, j.analyzer_prompt_version,
        j.analyzer_version, j.judge_model, j.judge_prompt_version, j.judge_result,
        j.judge_result->>'verdict' AS verdict,
        j.judge_result->'expected_correction' AS expected_correction,
        (a.id IS NOT NULL OR e.id IS NOT NULL OR n.id IS NOT NULL)
            AS has_assessment,
        CASE WHEN j.guard_type = 'security' THEN
            CASE a.parent_should_know WHEN true THEN 'true'
                WHEN false THEN 'false' ELSE 'null' END
            WHEN j.guard_type = 'newsletter' THEN
            CASE n.parent_should_know WHEN true THEN 'true'
                WHEN false THEN 'false' ELSE 'null' END
            ELSE CASE e.significant_exposure WHEN true THEN 'true'
                WHEN false THEN 'false' ELSE 'null' END
        END AS analyzer_decision,
        CASE WHEN j.guard_type = 'security' THEN a.diagnostics
            WHEN j.guard_type = 'newsletter' THEN n.diagnostics
            ELSE e.diagnostics END AS analyzer_diagnostics,
        CASE WHEN j.guard_type = 'security' THEN a.reason
            WHEN j.guard_type = 'newsletter' THEN n.reason
            ELSE e.reason END AS analyzer_reason,
        (j.guard_type = 'security' AND a.identity_verified = false)
            AS analyzer_identity_unverified,
        (j.analyzer_prompt_version LIKE '%-binary'
            OR (j.analyzer_version ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}'
                AND j.analyzer_version >= :binary_analyzer_version))
            AS binary_analyzer_contract
"""
_CANDIDATE_FROM = """    FROM guard_judge_evaluations AS j
    LEFT JOIN guard_simple_assessments AS a
        ON j.guard_type = 'security' AND j.assessment_id = a.id
    LEFT JOIN guard_exposure_assessments AS e
        ON j.guard_type = 'exposure' AND j.assessment_id = e.id
    LEFT JOIN guard_newsletter_assessments AS n
        ON j.guard_type = 'newsletter' AND j.assessment_id = n.id
    WHERE j.guard_type <> 'cognitive'
      AND j.created_at >= CASE j.guard_type
        WHEN 'security' THEN :security_since
        WHEN 'newsletter' THEN :newsletter_since
        ELSE :exposure_since END
"""
_LATEST_PER_ASSESSMENT_ORDER = """    ORDER BY j.guard_type, j.assessment_id, j.created_at DESC,
             j.updated_at DESC, j.id DESC
"""
_CLASSIFICATION_STAGES = """), classified AS (
    SELECT candidates.*,
        CASE
            WHEN analyzer_decision <> 'null' THEN NULL
            WHEN (analyzer_diagnostics->>'empty_context') = 'true'
              OR (analyzer_diagnostics->>'llm_skipped') = 'true'
              OR analyzer_diagnostics ? 'error'
              OR analyzer_reason IN (
                    'incomplete_media_evidence',
                    'incomplete_media_evidence_could_change_negative',
                    'exposure_analyzer_failed')
              OR analyzer_identity_unverified
              OR binary_analyzer_contract
            THEN 'operational'
            WHEN (guard_type = 'exposure'
                  AND jsonb_typeof(analyzer_diagnostics) = 'object')
              OR (analyzer_diagnostics->>'semantic_uncertainty') = 'true'
            THEN 'semantic'
            ELSE 'unclassified'
        END AS analyzer_null_kind
    FROM candidates
), reconciled AS (
    SELECT classified.*,
        CASE WHEN analyzer_null_kind = 'semantic'
            THEN 'false' ELSE analyzer_decision END
            AS reconciled_analyzer_decision
    FROM classified
), judged AS (
    SELECT reconciled.*,
        CASE WHEN verdict = 'correct' THEN reconciled_analyzer_decision
             WHEN expected_correction ? 'decision' THEN
                 CASE WHEN jsonb_typeof(expected_correction->'decision') = 'boolean'
                      THEN expected_correction->>'decision' ELSE 'null' END
             ELSE NULL
        END AS judge_decision
    FROM reconciled
"""
_EXCLUSION_STAGE = """), latest AS (
    SELECT judged.*,
        CASE
            WHEN judge_result IS NULL AND status = 'failed'
                THEN 'execution_failure'
            WHEN status = 'skipped' THEN 'judgment_skipped'
            WHEN judge_result IS NULL THEN 'judgment_pending'
            WHEN status <> 'completed' THEN 'judgment_not_completed'
            WHEN NOT has_assessment THEN 'missing_assessment'
            WHEN analyzer_null_kind = 'operational'
                THEN 'analyzer_operational_null'
            WHEN analyzer_null_kind = 'unclassified'
                THEN 'analyzer_unclassified_null'
            WHEN judge_decision IS NULL THEN
                CASE WHEN verdict = 'uncertain'
                    THEN 'judge_uncertain_no_correction'
                    ELSE 'judge_incorrect_no_correction' END
            WHEN judge_decision = 'null' THEN 'judge_null_correction'
            ELSE NULL
        END AS exclusion_reason
    FROM judged
)
"""
_PAIRED_EVALUATIONS_CTE = (
    "\nWITH candidates AS (\n"
    "    SELECT DISTINCT ON (j.guard_type, j.assessment_id)\n"
    + _CANDIDATE_COLUMNS
    + _CANDIDATE_FROM
    + _LATEST_PER_ASSESSMENT_ORDER
    + _CLASSIFICATION_STAGES
    + _EXCLUSION_STAGE
)
# Same classification rules over EVERY judged evaluation (no
# DISTINCT ON): the stratified sampling sweep uses this so frame
# membership is sweep-timing-independent and superseded judgments are
# recorded alongside the eligible ones they displaced.
_ALL_JUDGED_EVALUATIONS_CTE = (
    "\nWITH candidates AS (\n"
    "    SELECT\n"
    + _CANDIDATE_COLUMNS
    + _CANDIDATE_FROM
    + _CLASSIFICATION_STAGES
    + _EXCLUSION_STAGE
)


def _analyzer_mode_predicate(analyzer_mode: str | None) -> str:
    """SQL candidate predicate restricting an agreement population to one
    analyzer mode. Version metadata alone does not segment the default
    populations — the mode filter makes the separation explicit:
    ``universal`` matches the ``universal-`` prompt-version namespace,
    ``legacy`` everything else, ``None``/``all`` keeps the full mixed
    population (the historical default)."""
    if analyzer_mode in (None, "all"):
        return ""
    if analyzer_mode == "universal":
        return "    AND j.analyzer_prompt_version LIKE 'universal-%'\n"
    if analyzer_mode == "legacy":
        return (
            "    AND (j.analyzer_prompt_version IS NULL OR "
            "j.analyzer_prompt_version NOT LIKE 'universal-%')\n"
        )
    raise ValueError(f"invalid analyzer mode: {analyzer_mode!r}")


def paired_evaluations_cte(analyzer_mode: str | None = None) -> str:
    """The paired-evaluations CTE, optionally restricted to one analyzer mode."""
    return (
        "\nWITH candidates AS (\n"
        "    SELECT DISTINCT ON (j.guard_type, j.assessment_id)\n"
        + _CANDIDATE_COLUMNS
        + _CANDIDATE_FROM
        + _analyzer_mode_predicate(analyzer_mode)
        + _LATEST_PER_ASSESSMENT_ORDER
        + _CLASSIFICATION_STAGES
        + _EXCLUSION_STAGE
    )


def all_judged_evaluations_cte(analyzer_mode: str | None = None) -> str:
    """The all-judged-evaluations CTE, optionally mode-restricted."""
    return (
        "\nWITH candidates AS (\n"
        "    SELECT\n"
        + _CANDIDATE_COLUMNS
        + _CANDIDATE_FROM
        + _analyzer_mode_predicate(analyzer_mode)
        + _CLASSIFICATION_STAGES
        + _EXCLUSION_STAGE
    )


def cognitive_evaluations_cte() -> str:
    """The situation-level Cognitive Judge population.

    One row per (assessment, situation) — the latest judgment per
    situation (an assessment batch can judge several situations, and the
    same assessment can be re-judged under a newer judge prompt; the
    latest row per situation key wins). The analyzer decision is the
    situation-level policy outcome recorded on the job's analyzer
    output; the judge decision is the persisted final judgment.
    Exclusions are technical/operational only. A persisted judge result
    counts regardless of its LangSmith queue delivery status —
    ``queue_pending``/terminal queue failures are operational delivery
    concerns, never semantic disagreements — so the ONLY pending
    exclusion is a missing judge_result. Never-enrolled situations
    (no job row at all) are invisible here and reported through the
    matrix coverage block instead.
    """
    return """
WITH latest AS (
    SELECT DISTINCT ON (j.assessment_id, j.situation_key)
        j.id, j.guard_type, j.assessment_id, j.situation_key, j.created_at,
        j.updated_at, j.status, j.analyzer_model, j.analyzer_prompt_version,
        j.analyzer_version, j.judge_model, j.judge_prompt_version,
        j.judge_result, j.analyzer_output,
        (a.id IS NOT NULL) AS has_assessment,
        j.analyzer_output->>'analyzer_situation_decision' AS analyzer_decision,
        j.judge_result->>'final_judgment' AS judge_decision,
        CASE
            WHEN j.judge_result IS NULL AND j.status = 'failed'
                THEN 'execution_failure'
            WHEN j.judge_result IS NULL AND j.status = 'skipped'
                THEN 'judgment_skipped'
            WHEN j.judge_result IS NULL THEN 'judgment_pending'
            WHEN NOT (a.id IS NOT NULL) THEN 'missing_assessment'
            WHEN j.judge_result->>'final_judgment' IS NULL
                THEN 'judge_incomplete_result'
            ELSE NULL
        END AS exclusion_reason
    FROM guard_judge_evaluations AS j
    LEFT JOIN guard_simple_assessments AS a ON j.assessment_id = a.id
    WHERE j.guard_type = 'cognitive'
      AND j.created_at >= :cognitive_since
    ORDER BY j.assessment_id, j.situation_key, j.created_at DESC,
             j.updated_at DESC, j.id DESC
)
"""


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
        newsletter: GuardJudgeRuntimeConfig | None = None,
        cognitive: GuardJudgeRuntimeConfig | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._config: dict[str, GuardJudgeRuntimeConfig] = {
            "security": security,
            "exposure": exposure,
        }
        if newsletter is not None:
            self._config["newsletter"] = newsletter
        else:
            # Keep every guard-type keyed lookup safe (snapshot sections,
            # sample retention sweeps) even when the newsletter judge is
            # not configured — a disabled config with the exposure
            # retention window.
            self._config["newsletter"] = GuardJudgeRuntimeConfig(
                enabled=False,
                sampling_rate=0.0,
                provider="openai",
                model="",
                reasoning_effort="medium",
                timeout_seconds=60.0,
                max_retries=1,
                snapshot_retention_days=exposure.snapshot_retention_days,
            )
        if cognitive is not None:
            self._config["cognitive"] = cognitive
        else:
            # Same safe default for the situation-level Cognitive Judge.
            self._config["cognitive"] = GuardJudgeRuntimeConfig(
                enabled=False,
                sampling_rate=0.0,
                provider="openai",
                model="",
                reasoning_effort="medium",
                timeout_seconds=60.0,
                max_retries=1,
                snapshot_retention_days=exposure.snapshot_retention_days,
            )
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
                UNION ALL
                SELECT 'newsletter' AS guard_type, count(*) AS eligible_count
                FROM guard_newsletter_assessments WHERE created_at >= :since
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
                      AND guard_type <> 'cognitive'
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
        categories: dict[str, dict[str, int]] = {
            "security": {},
            "exposure": {},
            "newsletter": {},
        }
        for row in category_rows:
            categories[row["guard_type"]][row["category"]] = int(row["count"])

        guards = {}
        for name in ("security", "exposure", "newsletter"):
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

    async def agreement_matrix(
        self,
        *,
        period: str,
        guard_type: str | None = None,
        verdict: str | None = None,
        failure_category: str | None = None,
        analyzer_mode: str | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        now = now or datetime.now(timezone.utc)
        since = self._since(period, now)
        params = {
            "security_since": max(
                since,
                now - timedelta(days=self._config["security"].snapshot_retention_days),
            ),
            "exposure_since": max(
                since,
                now - timedelta(days=self._config["exposure"].snapshot_retention_days),
            ),
            "newsletter_since": max(
                since,
                now
                - timedelta(
                    days=self._config.get(
                        "newsletter", self._config["exposure"]
                    ).snapshot_retention_days
                ),
            ),
            "binary_analyzer_version": _BINARY_ANALYZER_VERSION,
            "guard_type": guard_type,
            "verdict": verdict,
            "failure_category": failure_category,
        }
        _analyzer_mode_predicate(analyzer_mode)  # validate before querying
        async with self._session_factory() as session:
            rows = await self._rows(
                session,
                paired_evaluations_cte(analyzer_mode)
                + """
                SELECT latest.guard_type,
                       latest.reconciled_analyzer_decision AS analyzer_decision,
                       latest.judge_decision, latest.exclusion_reason,
                       count(*) FILTER (WHERE latest.analyzer_null_kind = 'semantic')
                           AS semantic_count,
                       count(*) FILTER (WHERE s.id IS NOT NULL
                           AND s.status IN ('selected', 'reviewed'))
                           AS sample_selected,
                       count(*) FILTER (WHERE s.human_label IS NOT NULL)
                           AS sample_reviewed,
                       count(*) FILTER (WHERE s.id IS NULL)
                           AS sample_missing,
                       count(*) AS count
                FROM latest
                LEFT JOIN guard_review_samples AS s
                    ON s.evaluation_id = latest.id
                WHERE (CAST(:guard_type AS text) IS NULL
                       OR latest.guard_type = :guard_type)
                  AND (CAST(:verdict AS text) IS NULL OR
                       latest.judge_result->>'verdict' = :verdict)
                  AND (CAST(:failure_category AS text) IS NULL OR
                       latest.judge_result->'failure_categories' ? :failure_category)
                GROUP BY latest.guard_type, latest.reconciled_analyzer_decision,
                         latest.judge_decision, latest.exclusion_reason
                """,
                params,
            )

        matrices: dict[str, dict[str, Any]] = {}
        for name in ("security", "exposure", "newsletter"):
            guard_rows = [row for row in rows if row["guard_type"] == name]
            counts = {
                (row["analyzer_decision"], row["judge_decision"]): int(row["count"])
                for row in guard_rows
                if row["exclusion_reason"] is None
            }
            cell_sample_selected = {
                (row["analyzer_decision"], row["judge_decision"]): int(
                    row["sample_selected"] or 0
                )
                for row in guard_rows
                if row["exclusion_reason"] is None
            }
            cell_sample_reviewed = {
                (row["analyzer_decision"], row["judge_decision"]): int(
                    row["sample_reviewed"] or 0
                )
                for row in guard_rows
                if row["exclusion_reason"] is None
            }
            total = sum(counts.values())
            population = sum(int(row["count"]) for row in guard_rows)
            reconciled_semantic_null = sum(
                int(row["semantic_count"] or 0)
                for row in guard_rows
                if row["exclusion_reason"] is None
            )
            sample_missing = sum(
                int(row["sample_missing"] or 0)
                for row in guard_rows
                if row["exclusion_reason"] is None
            )
            excluded: dict[str, int] = {}
            excluded_analyzer: dict[str, dict[str, int]] = {}
            for row in guard_rows:
                reason = row["exclusion_reason"]
                if reason is not None:
                    count = int(row["count"])
                    excluded[reason] = excluded.get(reason, 0) + count
                    decision = row["analyzer_decision"]
                    if decision is not None:
                        by_decision = excluded_analyzer.setdefault(reason, {})
                        by_decision[decision] = by_decision.get(decision, 0) + count
            matrices[name] = {
                "population": population,
                "population_basis": _POPULATION_BASIS,
                "total": total,
                "reconciled_semantic_null": reconciled_semantic_null,
                # Matrix-population evaluations with no sampling-frame row
                # (arrived since the last sweep, or sweep backlog) — the
                # unprocessed population. Never assumed zero.
                "sample_missing": sample_missing,
                "cells": [
                    {
                        "analyzer_decision": analyzer,
                        "judge_decision": judge,
                        "count": count,
                        "percent": self._percent(count, total),
                        "sample_selected": cell_sample_selected.get(
                            (analyzer, judge), 0
                        ),
                        "sample_reviewed": cell_sample_reviewed.get(
                            (analyzer, judge), 0
                        ),
                    }
                    for analyzer in _MATRIX_DECISIONS
                    for judge in _MATRIX_DECISIONS
                    for count in [counts.get((analyzer, judge), 0)]
                ],
                # Analyzer-decision composition per exclusion reason (the
                # reconciled decision — the matrix's analyzer axis), so
                # positive decisions hidden inside an exclusion bucket stay
                # visible. Null corrections are never mapped to binary cells.
                "excluded": [
                    {
                        "reason": reason,
                        "count": excluded[reason],
                        "analyzer_decisions": {
                            decision: excluded_analyzer[reason][decision]
                            for decision in _EXCLUSION_DECISION_ORDER
                            if decision in excluded_analyzer.get(reason, {})
                        },
                    }
                    for reason in _EXCLUSION_REASONS
                    if reason in excluded
                ],
            }
        return {"period": period, "matrices": matrices}

    async def cognitive_agreement_matrix(
        self,
        *,
        period: str,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """The situation-level Cognitive Analyzer–Judge agreement matrix.

        Compares the analyzer's final situation decision with the
        judge's independent final judgment over three outcomes
        (alert / no_alert / review). Technical failures and pending
        evaluations are excluded from the semantic agreement counts and
        reported separately; every matrix cell and every per-stage
        disagreement count is drillable through
        :meth:`cognitive_evaluations`. Agreement is NOT accuracy — the
        judge is itself a model under evaluation.
        """
        now = now or datetime.now(timezone.utc)
        since = self._since(period, now)
        cognitive_since = max(
            since,
            now - timedelta(days=self._config["cognitive"].snapshot_retention_days),
        )
        async with self._session_factory() as session:
            rows = await self._rows(
                session,
                cognitive_evaluations_cte()
                + """
                SELECT latest.analyzer_decision, latest.judge_decision,
                       latest.exclusion_reason,
                       count(*) AS count
                FROM latest
                GROUP BY latest.analyzer_decision, latest.judge_decision,
                         latest.exclusion_reason
                """,
                {"cognitive_since": cognitive_since},
            )
            stage_rows = await self._rows(
                session,
                cognitive_evaluations_cte()
                + """
                SELECT stage_feedback.stage AS stage,
                       count(DISTINCT stage_feedback.evaluation_id) AS evaluations,
                       count(DISTINCT stage_feedback.evaluation_id)
                           FILTER (WHERE stage_feedback.disagreed) AS disagreements
                FROM (
                    SELECT latest.id AS evaluation_id,
                           f.feedback->>'stage' AS stage,
                           NOT COALESCE(
                               (f.feedback->>'agreement')::boolean, true
                           ) AS disagreed
                    FROM latest
                    CROSS JOIN LATERAL jsonb_array_elements(
                        COALESCE(
                            latest.judge_result->'stage_feedback', '[]'::jsonb
                        )
                    ) AS f(feedback)
                    WHERE latest.exclusion_reason IS NULL
                ) AS stage_feedback
                GROUP BY stage_feedback.stage
                ORDER BY stage_feedback.stage
                """,
                {"cognitive_since": cognitive_since},
            )
            # Coverage against ALL completed cognitive situations — the
            # denominator counts every situation the analyzer completed
            # (the persisted situation-count dimension), so situations
            # whose judge enrollment failed or never happened are
            # reported rather than silently shrinking the population.
            coverage_rows = await self._rows(
                session,
                """
                SELECT COALESCE(
                           sum((diagnostics->>'cognitive_situation_count')::int),
                           0
                       ) AS completed_situations,
                       count(*) AS completed_batches
                FROM guard_simple_assessments
                WHERE created_at >= :cognitive_since
                  AND diagnostics->>'cognitive_status' IN ('ready', 'requires_review')
                  AND diagnostics ? 'cognitive_situation_count'
                """,
                {"cognitive_since": cognitive_since},
            )
            enrolled_rows = await self._rows(
                session,
                cognitive_evaluations_cte()
                + """
                SELECT count(*) AS enrolled,
                       count(*) FILTER (
                           WHERE latest.judge_result->>'final_judgment' IS NOT NULL
                       ) AS judged
                FROM latest
                """,
                {"cognitive_since": cognitive_since},
            )

        counts: dict[tuple[str | None, str | None], int] = {}
        for row in rows:
            if row["exclusion_reason"] is None:
                counts[(row["analyzer_decision"], row["judge_decision"])] = int(
                    row["count"]
                )
        total = sum(counts.values())
        excluded: dict[str, int] = {}
        for row in rows:
            reason = row["exclusion_reason"]
            if reason is not None:
                excluded[reason] = excluded.get(reason, 0) + int(row["count"])
        population = sum(int(row["count"]) for row in rows)
        completed_situations = int(coverage_rows[0]["completed_situations"] or 0)
        enrolled_situations = int(enrolled_rows[0]["enrolled"] or 0)
        judged_situations = int(enrolled_rows[0]["judged"] or 0)
        coverage = {
            "completed_situations": completed_situations,
            "completed_batches": int(coverage_rows[0]["completed_batches"] or 0),
            "enrolled_situations": enrolled_situations,
            "judged_situations": judged_situations,
            # Situations the analyzer completed that never even enrolled a
            # judge job (enrollment failure or sampling below 100%) —
            # reported, never silently dropped from the denominator.
            "never_enrolled_situations": max(
                0, completed_situations - enrolled_situations
            ),
            "judge_coverage_percent": self._percent(
                judged_situations, completed_situations
            ),
        }
        stage_stats: dict[str, dict[str, Any]] = {}
        for row in stage_rows:
            evaluations = int(row["evaluations"] or 0)
            disagreements = int(row["disagreements"] or 0)
            stage_stats[row["stage"]] = {
                "evaluations": evaluations,
                "disagreements": disagreements,
                "agreements": evaluations - disagreements,
                "agreement_rate": self._percent(
                    evaluations - disagreements, evaluations
                ),
            }
        return {
            "period": period,
            "matrices": {
                "cognitive": {
                    "population": population,
                    "population_basis": (
                        "latest_judge_evaluation_per_assessment_and_situation"
                    ),
                    "total": total,
                    "cells": [
                        {
                            "analyzer_decision": analyzer,
                            "judge_decision": judge,
                            "count": counts.get((analyzer, judge), 0),
                            "percent": self._percent(
                                counts.get((analyzer, judge), 0), total
                            ),
                        }
                        for analyzer in _COGNITIVE_MATRIX_DECISIONS
                        for judge in _COGNITIVE_MATRIX_DECISIONS
                    ],
                    "excluded": [
                        {"reason": reason, "count": excluded[reason]}
                        for reason in GUARD_COGNITIVE_JUDGE_EXCLUSION_REASONS
                        if reason in excluded
                    ],
                    "stage_agreement": stage_stats,
                    "coverage": coverage,
                }
            },
        }

    async def cognitive_evaluations(
        self,
        *,
        period: str,
        analyzer_decision: str | None = None,
        judge_decision: str | None = None,
        stage: str | None = None,
        exclusion_reason: str | None = None,
        limit: int = 50,
        before_created_at: datetime | None = None,
        before_id: str | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """The situation-level drill-down browser population.

        Filters mirror the matrix axes (three-valued analyzer and judge
        decisions), the per-stage disagreement drill (evaluations where
        the judge disagreed on that stage) and the exclusion buckets.
        Cell and stage drills count EXACTLY the matrix population: the
        same latest-per-situation rows, restricted to non-excluded
        (paired) situations — an exclusion drill browses the excluded
        rows themselves.
        """
        now = now or datetime.now(timezone.utc)
        since = self._since(period, now)
        cognitive_since = max(
            since,
            now - timedelta(days=self._config["cognitive"].snapshot_retention_days),
        )
        limit = min(max(limit, 1), 100)
        async with self._session_factory() as session:
            rows = await self._rows(
                session,
                cognitive_evaluations_cte()
                + """
                SELECT l.id::text AS evaluation_id,
                       l.assessment_id::text AS assessment_id,
                       l.situation_key, l.guard_type, l.created_at, l.status,
                       l.analyzer_model, l.analyzer_prompt_version,
                       l.analyzer_version, l.judge_model,
                       l.judge_result->>'final_judgment' AS final_judgment,
                       l.analyzer_decision, l.judge_decision,
                       l.exclusion_reason
                FROM latest AS l
                WHERE (CAST(:analyzer_decision AS text) IS NULL OR
                       l.analyzer_decision = :analyzer_decision)
                  AND (CAST(:judge_decision AS text) IS NULL OR
                       l.judge_decision = :judge_decision)
                  AND (CAST(:exclusion_reason AS text) IS NULL OR
                       l.exclusion_reason = :exclusion_reason)
                  AND (NOT :require_paired OR l.exclusion_reason IS NULL)
                  AND (
                       CAST(:stage AS text) IS NULL
                       OR EXISTS (
                           SELECT 1 FROM jsonb_array_elements(
                               COALESCE(
                                   l.judge_result->'stage_feedback',
                                   '[]'::jsonb
                               )
                           ) AS f(feedback)
                           WHERE f.feedback->>'stage' = :stage
                             AND NOT COALESCE(
                                 (f.feedback->>'agreement')::boolean, true
                             )
                       )
                  )
                  AND (CAST(:before_created_at AS timestamptz) IS NULL OR
                       (l.created_at, l.id) <
                       (:before_created_at, CAST(:before_id AS uuid)))
                ORDER BY l.created_at DESC, l.id DESC
                LIMIT :limit
                """,
                {
                    "cognitive_since": cognitive_since,
                    "analyzer_decision": analyzer_decision,
                    "judge_decision": judge_decision,
                    "stage": stage,
                    "exclusion_reason": exclusion_reason,
                    # Cell and stage drills must reproduce the exact
                    # matrix population: only situations that land in a
                    # cell (no exclusion) qualify. Exclusion drills and
                    # the unfiltered browse keep the full population.
                    "require_paired": (
                        exclusion_reason is None
                        and (
                            analyzer_decision is not None
                            or judge_decision is not None
                            or stage is not None
                        )
                    ),
                    "before_created_at": before_created_at,
                    "before_id": before_id,
                    "limit": limit + 1,
                },
            )
        has_more = len(rows) > limit
        rows = rows[:limit]
        for row in rows:
            row["created_at"] = row["created_at"].isoformat()
        next_cursor = None
        if has_more and rows:
            next_cursor = {
                "created_at": rows[-1]["created_at"],
                "id": rows[-1]["evaluation_id"],
            }
        return {"period": period, "items": rows, "next_cursor": next_cursor}

    async def evaluations(
        self,
        *,
        period: str,
        guard_type: str | None = None,
        verdict: str | None = None,
        failure_category: str | None = None,
        analyzer_mode: str | None = None,
        potential_category: str | None = None,
        analyzer_decision: str | None = None,
        judge_decision: str | None = None,
        exclusion_reason: str | None = None,
        limit: int = 50,
        before_created_at: datetime | None = None,
        before_id: str | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        now = now or datetime.now(timezone.utc)
        since = self._since(period, now)
        security_since = max(
            since,
            now - timedelta(days=self._config["security"].snapshot_retention_days),
        )
        exposure_since = max(
            since,
            now - timedelta(days=self._config["exposure"].snapshot_retention_days),
        )
        newsletter_since = max(
            since,
            now
            - timedelta(
                days=self._config.get(
                    "newsletter", self._config["exposure"]
                ).snapshot_retention_days
            ),
        )
        limit = min(max(limit, 1), 100)
        _analyzer_mode_predicate(analyzer_mode)  # validate before querying
        async with self._session_factory() as session:
            rows = await self._rows(
                session,
                paired_evaluations_cte(analyzer_mode)
                + """
                SELECT l.id::text AS evaluation_id,
                       l.assessment_id::text AS assessment_id,
                       l.guard_type, l.created_at, l.status,
                       l.analyzer_model, l.analyzer_prompt_version,
                       l.analyzer_version, l.judge_model,
                       l.judge_result->>'verdict' AS verdict,
                       l.judge_result->'failure_categories' AS failure_categories,
                       l.reconciled_analyzer_decision AS analyzer_decision,
                       l.judge_decision, l.analyzer_null_kind,
                       l.exclusion_reason
                FROM latest AS l
                WHERE (CAST(:exclusion_reason AS text) IS NOT NULL
                       OR l.judge_result IS NOT NULL)
                  AND (NOT :require_paired OR l.status = 'completed')
                  AND (CAST(:guard_type AS text) IS NULL OR l.guard_type = :guard_type)
                  AND (CAST(:verdict AS text) IS NULL OR
                       l.judge_result->>'verdict' = :verdict)
                  AND (CAST(:failure_category AS text) IS NULL OR
                       l.judge_result->'failure_categories' ? :failure_category)
                  AND (CAST(:potential_category AS text) IS NULL OR
                       l.judge_result->'failure_categories' ? :potential_category)
                  AND (CAST(:analyzer_decision AS text) IS NULL OR
                       l.reconciled_analyzer_decision = :analyzer_decision)
                  AND (CAST(:judge_decision AS text) IS NULL OR
                       l.judge_decision = :judge_decision)
                  AND (CAST(:exclusion_reason AS text) IS NULL OR
                       l.exclusion_reason = :exclusion_reason)
                  AND (NOT :require_paired OR l.exclusion_reason IS NULL)
                  AND (CAST(:before_created_at AS timestamptz) IS NULL OR
                       (l.created_at, l.id) <
                       (:before_created_at, CAST(:before_id AS uuid)))
                ORDER BY l.created_at DESC, l.id DESC
                LIMIT :limit
                """,
                {
                    "security_since": security_since,
                    "exposure_since": exposure_since,
                    "newsletter_since": newsletter_since,
                    # Decision filters drill into the binary 2×2 population:
                    # only evaluations that actually land in a matrix cell
                    # (binary analyzer AND binary judge decision — a judge
                    # null correction is not a decision disagreement) count
                    # as paired. Exclusion drill-throughs browse the excluded
                    # rows themselves and never require pairing.
                    "require_paired": (
                        exclusion_reason is None
                        and (
                            analyzer_decision is not None or judge_decision is not None
                        )
                    ),
                    "binary_analyzer_version": _BINARY_ANALYZER_VERSION,
                    "guard_type": guard_type,
                    "verdict": verdict,
                    "failure_category": failure_category,
                    "potential_category": potential_category,
                    "analyzer_decision": analyzer_decision,
                    "judge_decision": judge_decision,
                    "exclusion_reason": exclusion_reason,
                    "before_created_at": before_created_at,
                    "before_id": before_id,
                    "limit": limit + 1,
                },
            )
        has_more = len(rows) > limit
        rows = rows[:limit]
        for row in rows:
            row["created_at"] = row["created_at"].isoformat()
            row["failure_categories"] = row["failure_categories"] or []
        next_cursor = None
        if has_more and rows:
            next_cursor = {
                "created_at": rows[-1]["created_at"],
                "id": rows[-1]["evaluation_id"],
            }
        return {"period": period, "items": rows, "next_cursor": next_cursor}

    async def evaluation_detail(
        self, *, evaluation_id: str, reviewer_user_id: str
    ) -> dict[str, Any] | None:
        async with self._session_factory() as session:
            row = (
                await session.execute(
                    select(GuardJudgeEvaluationRow)
                    .where(
                        GuardJudgeEvaluationRow.id == UUID(evaluation_id),
                        GuardJudgeEvaluationRow.judge_result.is_not(None),
                    )
                    .with_for_update()
                )
            ).scalar_one_or_none()
            if row is None:
                await session.rollback()
                return None
            retention_days = self._config[row.guard_type].snapshot_retention_days
            if row.created_at < datetime.now(timezone.utc) - timedelta(
                days=retention_days
            ):
                await session.rollback()
                return None
            session.add(
                GuardJudgeReviewEventRow(
                    evaluation_id=evaluation_id,
                    reviewer_user_id=reviewer_user_id,
                    event_type="snapshot_viewed",
                )
            )
            review_rows = await self._rows(
                session,
                """
                SELECT reviewer_user_id::text AS reviewer_user_id,
                       human_verdict, ground_truth, created_at
                FROM guard_judge_review_events
                WHERE evaluation_id = :evaluation_id
                  AND event_type = 'human_review'
                ORDER BY created_at DESC
                """,
                {"evaluation_id": evaluation_id},
            )
            detail = {
                "evaluation_id": str(row.id),
                "assessment_id": str(row.assessment_id),
                "guard_type": row.guard_type,
                "situation_key": row.situation_key,
                "serialized_input": row.serialized_input,
                "analyzer_output": row.analyzer_output,
                "analyzer_policy": row.analyzer_policy,
                "context_hash": row.context_hash,
                "analyzer_model": row.analyzer_model,
                "analyzer_prompt_version": row.analyzer_prompt_version,
                "analyzer_version": row.analyzer_version,
                "judge_prompt_version": row.judge_prompt_version,
                "configured_judge_model": row.configured_judge_model,
                "configured_judge_provider": row.configured_judge_provider,
                "judge_result": row.judge_result,
                "status": row.status,
                "attempt_count": row.attempt_count,
                "queue_attempt_count": row.queue_attempt_count,
                "budget_date": row.budget_date.isoformat() if row.budget_date else None,
                "reserved_cost_usd": (
                    float(row.reserved_cost_usd)
                    if row.reserved_cost_usd is not None
                    else None
                ),
                "created_at": row.created_at.isoformat(),
                "updated_at": row.updated_at.isoformat(),
                "judge_model": row.judge_model,
                "judge_provider": row.judge_provider,
                "judge_run_start_time": row.judge_run_start_time,
                "latency_ms": row.latency_ms,
                "prompt_tokens": row.prompt_tokens,
                "completion_tokens": row.completion_tokens,
                "total_tokens": row.total_tokens,
                "estimated_cost_usd": (
                    float(row.estimated_cost_usd)
                    if row.estimated_cost_usd is not None
                    else None
                ),
                "price_version": row.price_version,
                "langsmith_url": self._langsmith_url(row.judge_run_id),
                "human_reviews": [
                    {**review, "created_at": review["created_at"].isoformat()}
                    for review in review_rows
                ],
            }
            await session.commit()
        return detail

    async def record_human_review(
        self,
        *,
        evaluation_id: str,
        reviewer_user_id: str,
        human_verdict: str,
        ground_truth: dict[str, Any] | None = None,
    ) -> bool:
        """Append an immutable human_review event with optional ground truth.

        ``ground_truth`` is the explicit human ground truth for the event —
        required for ``both_incorrect`` and, for the other verdicts, an
        authoritative correction recorded as a new review event (the only
        correction path; approvals never carry ground truth). It is
        validated against the evaluation's guard type: strictly a
        true/false decision, Exposure ``category`` (positive decisions
        only, contract values), Security ``child_role`` (enum values), and
        nothing for Newsletter.
        """
        if human_verdict not in {
            "analyzer_correct",
            "judge_correct",
            "both_incorrect",
            "insufficient_information",
        }:
            raise ValueError("invalid human verdict")
        if human_verdict == "insufficient_information" and ground_truth is not None:
            raise ValueError("insufficient_information carries no ground truth")
        if human_verdict == "both_incorrect" and not ground_truth:
            raise ValueError("both_incorrect requires explicit human ground truth")
        async with self._session_factory() as session:
            row = (
                await session.execute(
                    select(GuardJudgeEvaluationRow)
                    .where(
                        GuardJudgeEvaluationRow.id == UUID(evaluation_id),
                        GuardJudgeEvaluationRow.judge_result.is_not(None),
                    )
                    .with_for_update()
                )
            ).scalar_one_or_none()
            if row is None:
                await session.rollback()
                return False
            if row.created_at < datetime.now(timezone.utc) - timedelta(
                days=self._config[row.guard_type].snapshot_retention_days
            ):
                await session.rollback()
                return False
            if ground_truth is not None:
                error = validate_explicit_ground_truth(row.guard_type, ground_truth)
                if error is not None:
                    await session.rollback()
                    raise ValueError(error)
            # SQLAlchemy's JSONB bind serializes None to JSON null (not SQL
            # NULL), which the ground-truth CHECK rejects — only set the
            # attribute when there is a payload.
            event = GuardJudgeReviewEventRow(
                evaluation_id=evaluation_id,
                reviewer_user_id=reviewer_user_id,
                event_type="human_review",
                human_verdict=human_verdict,
            )
            if ground_truth is not None:
                event.ground_truth = ground_truth
            session.add(event)
            await session.commit()
            return True

    @staticmethod
    def _since(period: str, now: datetime) -> datetime:
        if period == "today":
            return datetime.combine(now.date(), time.min, tzinfo=timezone.utc)
        if period == "all":
            # Retained-data window; the caller caps it by retention anyway.
            return datetime(1970, 1, 1, tzinfo=timezone.utc)
        return now - timedelta(
            hours=24 if period == "24h" else 24 * (7 if period == "7d" else 30)
        )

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
                    id, created_at, updated_at, guard_type, assessment_id,
                    judge_result, judge_run_id
                FROM guard_judge_evaluations
                WHERE created_at >= :since AND judge_result IS NOT NULL
                ORDER BY guard_type, assessment_id, created_at DESC
            )
            SELECT j.id::text AS evaluation_id, j.updated_at AS timestamp,
                j.guard_type, j.assessment_id,
                CASE WHEN j.guard_type = 'security' THEN
                    CASE a.parent_should_know WHEN true THEN 'yes'
                        WHEN false THEN 'no' ELSE 'uncertain' END
                    WHEN j.guard_type = 'newsletter' THEN
                    CASE n.parent_should_know WHEN true THEN 'yes'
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
            LEFT JOIN guard_newsletter_assessments AS n
                ON j.guard_type = 'newsletter' AND j.assessment_id = n.id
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
