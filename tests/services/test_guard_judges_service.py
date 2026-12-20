from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from echo_v2.services.guard_judges_service import (
    GuardJudgeRuntimeConfig,
    GuardJudgesService,
)


class _Mappings:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self._rows = rows

    def all(self) -> list[dict[str, Any]]:
        return self._rows


class _Result:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self._rows = rows

    def mappings(self) -> _Mappings:
        return _Mappings(self._rows)


class _Session:
    def __init__(self, rows: dict[str, list[dict[str, Any]]]) -> None:
        self.rows = rows
        self.queries: list[str] = []
        self.params: list[dict[str, Any] | None] = []

    async def execute(self, statement, params=None):
        sql = str(statement)
        self.queries.append(sql)
        self.params.append(params)
        if "SELECT l.id::text AS evaluation_id" in sql:
            key = "evaluation_list"
        elif "GROUP BY latest.guard_type" in sql:
            key = "agreement_matrix"
        elif "UNION ALL" in sql:
            key = "eligible"
        elif "evaluated_count" in sql:
            key = "evaluations"
        elif "judge_model, analyzer_model" in sql:
            key = "verdict_trends"
        elif "AS failure(category)" in sql:
            key = "categories"
        elif "pending_jobs" in sql:
            key = "health"
        elif "reserved_cost_usd" in sql:
            key = "budget"
        elif "analyzer_decision" in sql:
            key = "disagreements"
        else:
            raise AssertionError(f"unexpected query: {sql}")
        return _Result(self.rows.get(key, []))


class _SessionContext:
    def __init__(self, session: _Session) -> None:
        self.session = session

    async def __aenter__(self) -> _Session:
        return self.session

    async def __aexit__(self, *args: object) -> None:
        return None


class _SessionFactory:
    def __init__(self, rows: dict[str, list[dict[str, Any]]]) -> None:
        self.session = _Session(rows)

    def __call__(self) -> _SessionContext:
        return _SessionContext(self.session)


def _config(*, enabled: bool = True) -> GuardJudgeRuntimeConfig:
    return GuardJudgeRuntimeConfig(
        enabled=enabled,
        sampling_rate=0.25,
        provider="openai",
        model="gpt-5.4",
        reasoning_effort="medium",
        timeout_seconds=60,
        max_retries=1,
        snapshot_retention_days=30,
    )


def _service(rows: dict[str, list[dict[str, Any]]]) -> GuardJudgesService:
    return GuardJudgesService(
        session_factory=_SessionFactory(rows),  # type: ignore[arg-type]
        security=_config(),
        exposure=_config(enabled=False),
        daily_cost_limit_usd=10.0,
    )


async def test_disagreement_query_classifies_newsletter_decisions() -> None:
    """The disagreements query must read the newsletter decision from
    guard_newsletter_assessments (parent_should_know), not fall through to
    the Exposure columns — newsletter rows would otherwise render as
    'uncertain'."""
    rows: dict[str, list[dict[str, Any]]] = {}
    service = _service(rows)
    await service.snapshot(period="24h")
    await service.agreement_matrix(period="24h")
    factory = service._session_factory
    assert isinstance(factory, _SessionFactory)
    queries = factory.session.queries
    disagreement_sql = [q for q in queries if "j.judge_result->>'verdict' IN" in q]
    assert disagreement_sql, "disagreements query not issued"
    sql = disagreement_sql[0]
    # The newsletter decision branch exists and reads n.parent_should_know.
    assert "WHEN j.guard_type = 'newsletter' THEN" in sql
    assert "CASE n.parent_should_know WHEN true THEN 'yes'" in sql
    # Exactly one newsletter join (no duplicated JOIN).
    assert sql.count("LEFT JOIN guard_newsletter_assessments AS n") == 1
    # The agreement-matrix population CTE also classifies newsletter rows.
    matrix_sql = [q for q in queries if "GROUP BY latest.guard_type" in q]
    assert matrix_sql
    assert "WHEN j.guard_type = 'newsletter' THEN" in matrix_sql[0]
    assert ":newsletter_since" in matrix_sql[0]


async def test_snapshot_aggregates_verdicts_operations_and_budget_separately() -> None:
    service = _service(
        {
            "eligible": [
                {"guard_type": "security", "eligible_count": 10},
                {"guard_type": "exposure", "eligible_count": 4},
            ],
            "evaluations": [
                {
                    "guard_type": "security",
                    "evaluated_count": 4,
                    "correct_count": 2,
                    "incorrect_count": 1,
                    "uncertain_count": 1,
                    "potential_false_negatives": 1,
                    "potential_false_positives": 1,
                    "average_latency_ms": 100.0,
                    "p95_latency_ms": 250.0,
                    "prompt_tokens": 500,
                    "completion_tokens": 100,
                    "total_tokens": 600,
                    "estimated_cost_usd": 0.012,
                }
            ],
            "verdict_trends": [
                {
                    "day": datetime(2026, 11, 30, tzinfo=timezone.utc),
                    "guard_type": "security",
                    "verdict": "incorrect",
                    "count": 1,
                }
            ],
            "categories": [
                {
                    "guard_type": "security",
                    "category": "potential_false_negative",
                    "count": 1,
                },
                {
                    "guard_type": "security",
                    "category": "evidence_incomplete",
                    "count": 1,
                },
            ],
            "health": [
                {
                    "guard_type": "security",
                    "pending_jobs": 2,
                    "running_jobs": 1,
                    "completed_jobs": 4,
                    "failed_jobs": 2,
                    "skipped_jobs": 1,
                    "budget_deferred_jobs": 1,
                    "oldest_pending_age_seconds": 120.0,
                    "execution_retries": 3,
                    "langsmith_retries": 2,
                    "execution_failures": 1,
                    "langsmith_delivery_failures": 1,
                    "langsmith_delivery_pending": 1,
                    "langsmith_delivered": 2,
                    "langsmith_not_required": 2,
                }
            ],
            "budget": [
                {"guard_type": "security", "reserved_cost_usd": 0.75},
                {"guard_type": "exposure", "reserved_cost_usd": 0.25},
            ],
            "disagreements": [],
        }
    )

    result = await service.snapshot(
        period="7d", now=datetime(2026, 11, 30, tzinfo=timezone.utc)
    )
    security = result["guards"]["security"]
    exposure = result["guards"]["exposure"]

    assert security["statistics"]["eligible_assessments"] == 10
    assert security["statistics"]["evaluated_assessments"] == 4
    assert security["statistics"]["evaluation_coverage_percent"] == 40.0
    assert security["statistics"]["correct_percent"] == 50.0
    assert security["statistics"]["incorrect_percent"] == 25.0
    assert security["statistics"]["uncertain_percent"] == 25.0
    assert security["statistics"]["potential_false_negatives"] == 1
    assert security["statistics"]["failure_categories"]["evidence_incomplete"] == 1
    assert security["statistics"]["p95_latency_ms"] == 250.0
    assert security["statistics"]["total_tokens"] == 600
    assert security["statistics"]["estimated_cost_usd"] == 0.012
    assert security["operations"]["execution_failures"] == 1
    assert security["operations"]["langsmith_delivery_failures"] == 1
    assert security["operations"]["langsmith_retries"] == 2
    assert result["verdict_trends"][0]["verdict"] == "incorrect"
    assert result["verdict_trends"][0]["count"] == 1
    assert all("explanation" not in row for row in result["disagreements"])
    assert all("expected_correction" not in row for row in result["disagreements"])
    assert result["daily_budget_utilization"] == {
        "reserved_usd": 1.0,
        "limit_usd": 10.0,
        "percent": 10.0,
    }
    assert exposure["statistics"]["eligible_assessments"] == 4
    assert exposure["config"]["enabled"] is False
    queries = service._session_factory.session.queries
    assert all("serialized_input" not in query for query in queries)
    assert all("analyzer_output" not in query for query in queries)
    assert all("explanation" not in query for query in queries)
    assert all("expected_correction" not in query for query in queries)


async def test_empty_disabled_snapshot_has_no_fabricated_accuracy_or_langsmith_link() -> (
    None
):
    service = GuardJudgesService(
        session_factory=_SessionFactory({}),  # type: ignore[arg-type]
        security=_config(enabled=False),
        exposure=_config(enabled=False),
        daily_cost_limit_usd=0.0,
    )

    result = await service.snapshot(
        period="today", now=datetime(2026, 11, 30, 9, tzinfo=timezone.utc)
    )
    security = result["guards"]["security"]
    assert security["config"]["enabled"] is False
    assert security["config"]["sampling_rate"] == 0.25
    assert security["statistics"]["eligible_assessments"] == 0
    assert security["statistics"]["evaluation_coverage_percent"] is None
    assert security["statistics"]["correct_percent"] is None
    assert security["statistics"]["failure_categories"] == {}
    assert result["disagreements"] == []
    assert result["daily_budget_utilization"]["percent"] is None


async def test_evaluation_list_filters_without_loading_sensitive_snapshots() -> None:
    rows = [
        {
            "evaluation_id": "evaluation-1",
            "assessment_id": "assessment-1",
            "guard_type": "security",
            "created_at": datetime(2026, 11, 30, tzinfo=timezone.utc),
            "status": "completed",
            "analyzer_model": "gpt-6-luna",
            "analyzer_prompt_version": "prompt-v1",
            "analyzer_version": "analyzer-v1",
            "judge_model": "gpt-5.4",
            "verdict": "incorrect",
            "failure_categories": ["potential_false_negative"],
            "analyzer_decision": "false",
        }
    ]
    service = _service({"evaluation_list": rows})

    result = await service.evaluations(
        period="7d",
        guard_type="security",
        verdict="incorrect",
        failure_category="potential_false_negative",
        potential_category="potential_false_negative",
        limit=10,
        now=datetime(2026, 11, 30, tzinfo=timezone.utc),
    )

    assert result["items"][0]["evaluation_id"] == "evaluation-1"
    assert result["items"][0]["created_at"] == "2026-11-30T00:00:00+00:00"
    query = service._session_factory.session.queries[-1]
    assert "serialized_input" not in query
    assert "analyzer_output" not in query
    assert "judge_result->>'explanation'" not in query
    params = service._session_factory.session.params[-1]
    assert params["guard_type"] == "security"
    assert params["verdict"] == "incorrect"
    assert params["potential_category"] == "potential_false_negative"


async def test_agreement_matrix_is_binary_and_reconciles_semantic_nulls() -> None:
    service = _service(
        {
            "agreement_matrix": [
                {
                    "guard_type": "security",
                    "analyzer_decision": "true",
                    "judge_decision": "true",
                    "exclusion_reason": None,
                    "semantic_count": 0,
                    "sample_selected": 0,
                    "sample_reviewed": 0,
                    "sample_missing": 0,
                    "count": 2,
                },
                {
                    "guard_type": "security",
                    "analyzer_decision": "false",
                    "judge_decision": "false",
                    "exclusion_reason": None,
                    "semantic_count": 1,
                    "sample_selected": 2,
                    "sample_reviewed": 1,
                    "sample_missing": 0,
                    "count": 3,
                },
                {
                    "guard_type": "security",
                    "analyzer_decision": "false",
                    "judge_decision": "true",
                    "exclusion_reason": None,
                    "semantic_count": 0,
                    "sample_selected": 0,
                    "sample_reviewed": 0,
                    "sample_missing": 0,
                    "count": 1,
                },
                {
                    "guard_type": "security",
                    "analyzer_decision": "null",
                    "judge_decision": None,
                    "exclusion_reason": "analyzer_operational_null",
                    "semantic_count": 0,
                    "sample_selected": 0,
                    "sample_reviewed": 0,
                    "sample_missing": 0,
                    "count": 4,
                },
                {
                    "guard_type": "security",
                    "analyzer_decision": "null",
                    "judge_decision": None,
                    "exclusion_reason": "analyzer_unclassified_null",
                    "semantic_count": 0,
                    "sample_selected": 0,
                    "sample_reviewed": 0,
                    "sample_missing": 0,
                    "count": 2,
                },
                {
                    "guard_type": "security",
                    "analyzer_decision": "true",
                    "judge_decision": "null",
                    "exclusion_reason": "judge_null_correction",
                    "semantic_count": 0,
                    "sample_selected": 0,
                    "sample_reviewed": 0,
                    "sample_missing": 0,
                    "count": 1,
                },
                {
                    "guard_type": "security",
                    "judge_decision": None,
                    "analyzer_decision": "false",
                    "exclusion_reason": "judge_uncertain_no_correction",
                    "semantic_count": 0,
                    "sample_selected": 0,
                    "sample_reviewed": 0,
                    "sample_missing": 0,
                    "count": 3,
                },
                {
                    "guard_type": "security",
                    "judge_decision": None,
                    "analyzer_decision": "false",
                    "exclusion_reason": "judge_incorrect_no_correction",
                    "semantic_count": 0,
                    "sample_selected": 0,
                    "sample_reviewed": 0,
                    "sample_missing": 0,
                    "count": 1,
                },
                {
                    "guard_type": "security",
                    "judge_decision": None,
                    "analyzer_decision": "true",
                    "exclusion_reason": "execution_failure",
                    "semantic_count": 0,
                    "sample_selected": 0,
                    "sample_reviewed": 0,
                    "sample_missing": 0,
                    "count": 1,
                },
                {
                    "guard_type": "security",
                    "judge_decision": None,
                    "analyzer_decision": "false",
                    "exclusion_reason": "judgment_skipped",
                    "semantic_count": 0,
                    "sample_selected": 0,
                    "sample_reviewed": 0,
                    "sample_missing": 0,
                    "count": 1,
                },
                {
                    "guard_type": "security",
                    "judge_decision": None,
                    "analyzer_decision": "false",
                    "exclusion_reason": "judgment_pending",
                    "semantic_count": 0,
                    "sample_selected": 0,
                    "sample_reviewed": 0,
                    "sample_missing": 0,
                    "count": 2,
                },
                {
                    "guard_type": "security",
                    "judge_decision": None,
                    "analyzer_decision": "false",
                    "exclusion_reason": "judgment_not_completed",
                    "semantic_count": 0,
                    "sample_selected": 0,
                    "sample_reviewed": 0,
                    "sample_missing": 0,
                    "count": 1,
                },
                {
                    "guard_type": "security",
                    "judge_decision": None,
                    "analyzer_decision": "null",
                    "exclusion_reason": "missing_assessment",
                    "semantic_count": 0,
                    "sample_selected": 0,
                    "sample_reviewed": 0,
                    "sample_missing": 0,
                    "count": 1,
                },
            ]
        }
    )

    result = await service.agreement_matrix(
        period="7d",
        guard_type="security",
        verdict="incorrect",
        failure_category="evidence_incomplete",
        now=datetime(2026, 11, 30, tzinfo=timezone.utc),
    )

    security = result["matrices"]["security"]
    assert security["population"] == 23
    assert security["population_basis"] == "latest_judge_evaluation_per_assessment"
    assert security["total"] == 6
    assert security["reconciled_semantic_null"] == 1
    assert len(security["cells"]) == 4
    by_pair = {
        (cell["analyzer_decision"], cell["judge_decision"]): cell
        for cell in security["cells"]
    }
    assert set(by_pair) == {
        ("true", "true"),
        ("true", "false"),
        ("false", "true"),
        ("false", "false"),
    }
    assert by_pair[("true", "true")]["count"] == 2
    assert by_pair[("true", "true")]["percent"] == 33.33
    assert by_pair[("false", "false")]["count"] == 3
    assert by_pair[("false", "false")]["percent"] == 50.0
    # Sampling counts join the same matrix population: the false/false
    # cell (the fixture row carrying sample counts) reports them; the
    # other eligible cells stay at zero.
    assert by_pair[("false", "false")]["sample_selected"] == 2
    assert by_pair[("false", "false")]["sample_reviewed"] == 1
    assert by_pair[("true", "true")]["sample_selected"] == 0
    assert by_pair[("true", "true")]["sample_reviewed"] == 0
    assert security["sample_missing"] == 0
    assert by_pair[("false", "true")]["count"] == 1
    assert by_pair[("true", "false")]["count"] == 0
    assert by_pair[("true", "false")]["percent"] == 0.0
    assert security["excluded"] == [
        {
            "reason": "execution_failure",
            "count": 1,
            "analyzer_decisions": {"true": 1},
        },
        {
            "reason": "judgment_skipped",
            "count": 1,
            "analyzer_decisions": {"false": 1},
        },
        {
            "reason": "judgment_pending",
            "count": 2,
            "analyzer_decisions": {"false": 2},
        },
        {
            "reason": "judgment_not_completed",
            "count": 1,
            "analyzer_decisions": {"false": 1},
        },
        {
            "reason": "missing_assessment",
            "count": 1,
            "analyzer_decisions": {"null": 1},
        },
        {
            "reason": "analyzer_operational_null",
            "count": 4,
            "analyzer_decisions": {"null": 4},
        },
        {
            "reason": "analyzer_unclassified_null",
            "count": 2,
            "analyzer_decisions": {"null": 2},
        },
        {
            "reason": "judge_null_correction",
            "count": 1,
            "analyzer_decisions": {"true": 1},
        },
        {
            "reason": "judge_uncertain_no_correction",
            "count": 3,
            "analyzer_decisions": {"false": 3},
        },
        {
            "reason": "judge_incorrect_no_correction",
            "count": 1,
            "analyzer_decisions": {"false": 1},
        },
    ]
    assert (
        security["total"] + sum(entry["count"] for entry in security["excluded"])
        == security["population"]
    )
    exposure = result["matrices"]["exposure"]
    assert exposure["population"] == 0
    assert exposure["population_basis"] == "latest_judge_evaluation_per_assessment"
    assert exposure["total"] == 0
    assert exposure["cells"][0]["count"] == 0
    assert exposure["excluded"] == []
    params = service._session_factory.session.params[0]
    assert "require_judgment" not in params
    assert "require_paired" not in params
    assert params["binary_analyzer_version"] == "2026-12-10.1"
    assert params["guard_type"] == "security"
    assert params["verdict"] == "incorrect"
    assert params["failure_category"] == "evidence_incomplete"
    query = service._session_factory.session.queries[0]
    assert "j.judge_result IS NOT NULL" not in query
    assert "j.status = 'completed'" not in query
    assert "analyzer_null_kind" in query
    assert "semantic_uncertainty" in query
    assert "exclusion_reason" in query
    assert "WHEN verdict = 'correct' THEN reconciled_analyzer_decision" in query
    assert "expected_correction ? 'decision'" in query


async def test_cell_evaluations_bind_decision_filters_including_null() -> None:
    service = _service({"evaluation_list": []})
    await service.evaluations(
        period="24h",
        guard_type="security",
        analyzer_decision="null",
        judge_decision="false",
        now=datetime(2026, 11, 30, tzinfo=timezone.utc),
    )

    params = service._session_factory.session.params[0]
    query = service._session_factory.session.queries[0]
    assert "require_judgment" not in params
    assert params["require_paired"] is True
    assert params["exclusion_reason"] is None
    assert params["binary_analyzer_version"] == "2026-12-10.1"
    assert params["analyzer_decision"] == "null"
    assert params["judge_decision"] == "false"
    assert "l.judge_result IS NOT NULL" in query
    assert "(NOT :require_paired OR l.status = 'completed')" in query
    assert "l.reconciled_analyzer_decision = :analyzer_decision" in query
    assert "l.judge_decision = :judge_decision" in query
    # Pairing means landing in a matrix cell: a binary analyzer decision AND
    # a binary judge decision. A judge null correction is not a decision
    # disagreement and never satisfies a paired drill-through.
    assert "(NOT :require_paired OR l.exclusion_reason IS NULL)" in query
    assert "l.is_paired" not in query


async def test_exclusion_evaluations_bind_reason_without_paired_requirement() -> None:
    service = _service({"evaluation_list": []})
    await service.evaluations(
        period="24h",
        guard_type="security",
        exclusion_reason="judge_null_correction",
        analyzer_decision="true",
        now=datetime(2026, 11, 30, tzinfo=timezone.utc),
    )

    params = service._session_factory.session.params[0]
    query = service._session_factory.session.queries[0]
    assert params["require_paired"] is False
    assert params["exclusion_reason"] == "judge_null_correction"
    assert params["analyzer_decision"] == "true"
    assert "l.exclusion_reason = :exclusion_reason" in query
    assert "(NOT :require_paired OR l.exclusion_reason IS NULL)" in query
    # Excluded rows may carry no judge result at all (pending, skipped,
    # failed): the judge-result requirement yields to the exclusion filter.
    assert "WHERE l.judge_result IS NOT NULL" not in query
    assert "(CAST(:exclusion_reason AS text) IS NOT NULL" in query


def test_langsmith_trace_link_is_only_present_with_workspace_and_project_configured() -> (
    None
):
    service = GuardJudgesService(
        session_factory=_SessionFactory({}),  # type: ignore[arg-type]
        security=_config(),
        exposure=_config(),
        daily_cost_limit_usd=10.0,
        langsmith_workspace_id="workspace-id",
        langsmith_project_id="project-id",
    )

    assert service._langsmith_url("run-id") == (
        "https://smith.langchain.com/o/workspace-id/projects/p/project-id"
        "?peek=run-id&peeked_trace=run-id"
    )
    assert _service({})._langsmith_url("run-id") is None


# --- Analyzer-mode population isolation (Universal Analyzer arm) ------------


def test_analyzer_mode_predicate_segments_universal_and_legacy() -> None:
    from echo_v2.services.guard_judges_service import _analyzer_mode_predicate

    assert _analyzer_mode_predicate(None) == ""
    assert _analyzer_mode_predicate("all") == ""
    universal = _analyzer_mode_predicate("universal")
    assert "LIKE 'universal-%'" in universal
    legacy = _analyzer_mode_predicate("legacy")
    assert "NOT LIKE 'universal-%'" in legacy
    assert "IS NULL" in legacy
    import pytest as _pytest

    with _pytest.raises(ValueError, match="invalid analyzer mode"):
        _analyzer_mode_predicate("everything")


def _matrix_service() -> tuple[GuardJudgesService, _Session]:
    service = _service({})
    factory = service._session_factory
    assert isinstance(factory, _SessionFactory)
    return service, factory.session


async def test_agreement_matrix_binds_universal_mode_filter() -> None:
    service, session = _matrix_service()
    await service.agreement_matrix(period="24h", analyzer_mode="universal")
    matrix_sql = [q for q in session.queries if "GROUP BY latest.guard_type" in q]
    assert matrix_sql
    assert "j.analyzer_prompt_version LIKE 'universal-%'" in matrix_sql[0]


async def test_agreement_matrix_binds_legacy_mode_filter() -> None:
    service, session = _matrix_service()
    await service.agreement_matrix(period="24h", analyzer_mode="legacy")
    matrix_sql = [q for q in session.queries if "GROUP BY latest.guard_type" in q]
    assert matrix_sql
    assert "NOT LIKE 'universal-%'" in matrix_sql[0]


async def test_agreement_matrix_default_mode_has_no_filter() -> None:
    service, session = _matrix_service()
    await service.agreement_matrix(period="24h")
    matrix_sql = [q for q in session.queries if "GROUP BY latest.guard_type" in q]
    assert matrix_sql
    assert "universal-%" not in matrix_sql[0]


async def test_agreement_matrix_rejects_invalid_mode() -> None:
    import pytest as _pytest

    service, _session = _matrix_service()
    with _pytest.raises(ValueError, match="invalid analyzer mode"):
        await service.agreement_matrix(period="24h", analyzer_mode="bogus")
