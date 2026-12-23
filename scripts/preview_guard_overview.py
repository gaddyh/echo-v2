"""Local preview server for the Echo Guard Overview product dashboard.

Starts a disposable Postgres (testcontainer), applies migrations, seeds
Guard product data (incidents, assessments, notifications, parent
feedback, AI costs, judge evaluations), and serves the REAL admin routes
(page + API) on localhost:8766 — including the Guard Overview page, the
agreement matrices and the Operations Center snapshot the overview page
composes. Prints the admin session link. Not for production — local
preview only. Never against a production database.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import uuid
from datetime import datetime, timedelta, timezone

import uvicorn
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from testcontainers.postgres import PostgresContainer

sys.path.insert(0, "src")

from echo_v2.app.guard_operations_routes import build_guard_operations_router
from echo_v2.persistence.db import run_migrations
from echo_v2.persistence.waiting_list_tokens import (
    InMemoryWaitingListSessionRepository,
)
from echo_v2.services.guard_judges_service import (
    GuardJudgeRuntimeConfig,
    GuardJudgesService,
)
from echo_v2.services.guard_overview_service import GuardOverviewService
from echo_v2.services.guard_review_sampling import (
    GuardReviewSamplingPolicy,
    GuardReviewSamplingService,
)
from echo_v2.services.ops_center_service import (
    OpsCenterService,
    OpsCenterSettings,
)
from echo_v2.services.ops_error_view import OpsErrorView, OpsErrorViewSettings
from echo_v2.services.ops_health_rules import OpsHealthRules
from echo_v2.services.waiting_list_token_service import WaitingListTokenService

ADMIN_USER = "00000000-0000-0000-0000-000000000001"
NOW = datetime.now(timezone.utc)


async def seed(session_factory) -> None:
    async def exec(sql: str, params: dict | None = None) -> None:
        async with session_factory() as session:
            await session.execute(text(sql), params or {})
            await session.commit()

    def uid() -> str:
        return str(uuid.uuid4())

    shay, dana, guardian = uid(), uid(), uid()
    conn_shay, conn_dana = uid(), uid()
    for user_id, phone, name in (
        (ADMIN_USER, "+972500000001", "Admin"),
        (shay, "+972500000002", "Shay"),
        (dana, "+972500000003", "Dana"),
        (guardian, "+972500000004", "Parent"),
    ):
        await exec(
            "INSERT INTO users (id, phone_number, first_name) VALUES (:id, :p, :n)",
            {"id": user_id, "p": phone, "n": name},
        )
    for cid, user_id in ((conn_shay, shay), (conn_dana, dana)):
        await exec(
            """
            INSERT INTO whatsapp_connections (id, user_id, provider,
                provider_connection_id, credentials, webhook_token_hash,
                connection_status)
            VALUES (:id, :uid, 'waha', :pcid, 'x', 'y', 'connected')
            """,
            {"id": cid, "uid": user_id, "pcid": f"echo-{cid[:8]}"},
        )
    # Active guardian links make both children Guard users (the admin
    # account and any link-less account stay excluded from the connected
    # users out of total Guard users metric).
    for child in (shay, dana):
        await exec(
            "INSERT INTO guardian_child_links (guardian_user_id, child_user_id,"
            " status) VALUES (:g, :c, 'active')",
            {"g": guardian, "c": child},
        )

    # --- Incidents (unique records, all three analyzers) --------------------
    def incident(
        incident_id: str,
        child: str,
        alert_type: str,
        *,
        ago: timedelta,
        closed: bool = False,
        recurrence_of: str | None = None,
        version: int = 1,
        assessments: list[str] | None = None,
        evidence: list[str] | None = None,
    ) -> tuple[str, dict]:
        return (
            """
            INSERT INTO alerted_incidents (id, child_user_id, chat_id,
                alert_type, summary, severity_summary,
                notified_severity_summary, evidence_message_ids,
                assessment_ids, last_seen_at, closed_at, related_incident_id,
                notification_version, created_at, updated_at)
            VALUES (:id, :child, :chat, :alert_type,
                'הומלצה התערבות הורית לאחר חשש בטיחותי מתמשך',
                'חומרה גבוהה', 'חומרה גבוהה',
                CAST(:evidence AS jsonb), CAST(:assessments AS jsonb),
                :at - interval '10 minutes',
                CASE WHEN :closed THEN :at - interval '1 hour' ELSE NULL END,
                :related, :version, :at, :at)
            """,
            {
                "id": incident_id,
                "child": child,
                "chat": "class-group@g.us",
                "alert_type": alert_type,
                "evidence": json.dumps(evidence or []),
                "assessments": json.dumps(assessments or []),
                "at": NOW - ago,
                "closed": closed,
                "related": recurrence_of,
                "version": version,
            },
        )

    a1, a2, a3, a4 = uid(), uid(), uid(), uid()
    for sql, params in (
        # Security: open incident today, two merged positive assessments.
        incident(
            "inc-security-open",
            shay,
            "security",
            ago=timedelta(hours=2),
            assessments=[a1, a2],
            evidence=["m1", "m2", "m3"],
        ),
        # Security: escalated (re-notified) two days ago.
        incident(
            "inc-security-esc", shay, "security", ago=timedelta(days=2), version=2
        ),
        # Security: recurrence linked to an older closed incident.
        incident(
            "inc-security-old", shay, "security", ago=timedelta(days=6), closed=True
        ),
        incident(
            "inc-security-rec",
            shay,
            "security",
            ago=timedelta(days=5),
            recurrence_of="inc-security-old",
        ),
        # Exposure: closed bullying incident nine days ago.
        incident(
            "inc-exposure-1", dana, "exposure", ago=timedelta(days=9), closed=True
        ),
        # Newsletter: open content incident four days ago.
        incident("inc-newsletter-1", dana, "newsletter", ago=timedelta(days=4)),
        # Yesterday 11:00 — inside 7d/30d, outside Today and 24h.
        incident("inc-boundary", shay, "security", ago=timedelta(days=1, hours=1)),
    ):
        await exec(sql, params)

    # --- Assessments (positive decisions, distinct from incidents) ----------
    assessment_sql = """
        INSERT INTO guard_simple_assessments (id, child_user_id, connection_id,
            chat_id, chat_type, timezone, window_start, window_end,
            parent_should_know, child_role, summary, reason,
            evidence_message_ids, input_message_ids, model, prompt_version,
            analyzer_version, diagnostics, created_at)
        VALUES (:id, :child, :conn, 'class-group@g.us', 'group',
                'Asia/Jerusalem', :ws, :we, :decision, 'target',
                'summary', 'reason', CAST(:ev AS jsonb), '[]',
                'gpt-5.6-luna', 'pv', 'av', '{}', :at)
        """
    for params in (
        {
            "id": a1,
            "child": shay,
            "conn": conn_shay,
            "ws": NOW - timedelta(hours=3),
            "we": NOW - timedelta(hours=2),
            "decision": True,
            "ev": json.dumps(["m1", "m2"]),
            "at": NOW - timedelta(hours=2),
        },
        {
            "id": a2,
            "child": shay,
            "conn": conn_shay,
            "ws": NOW - timedelta(hours=2),
            "we": NOW - timedelta(hours=1, minutes=50),
            "decision": True,
            "ev": json.dumps(["m2", "m3"]),
            "at": NOW - timedelta(hours=1, minutes=50),
        },
        {
            "id": a3,
            "child": shay,
            "conn": conn_shay,
            "ws": NOW - timedelta(days=6),
            "we": NOW - timedelta(days=6) + timedelta(hours=1),
            "decision": True,
            "ev": "[]",
            "at": NOW - timedelta(days=6),
        },
        {
            "id": a4,
            "child": dana,
            "conn": conn_dana,
            "ws": NOW - timedelta(hours=5),
            "we": NOW - timedelta(hours=4),
            "decision": False,
            "ev": "[]",
            "at": NOW - timedelta(hours=4),
        },
    ):
        await exec(assessment_sql, params)
    exposure_sql = """
        INSERT INTO guard_exposure_assessments (id, child_user_id,
            connection_id, chat_id, chat_type, timezone, window_start,
            window_end, target_version, significant_exposure, category,
            summary, reason, evidence_message_ids, input_message_ids, model,
            prompt_version, analyzer_version, created_at)
        VALUES (:id, :child, :conn, 'class-group@g.us', 'group',
                'Asia/Jerusalem', :ws, :we, 1, :decision, :category,
                'summary', 'reason', '[]', '[]', 'gpt-5.6-luna', 'pv', 'av',
                :at)
        """
    exposure_ids = [uid() for _ in range(5)]
    exposure_rows = (
        (dana, conn_dana, True, "bullying", timedelta(days=9)),
        (dana, conn_dana, True, "bullying", timedelta(days=3)),
        (shay, conn_shay, True, "violence", timedelta(days=12)),
        (shay, conn_shay, True, "coercion", timedelta(days=20)),
        (shay, conn_shay, False, None, timedelta(hours=6)),
    )
    for assessment_id, (child, conn, decision, category, ago) in zip(
        exposure_ids, exposure_rows
    ):
        await exec(
            exposure_sql,
            {
                "id": assessment_id,
                "child": child,
                "conn": conn,
                "ws": NOW - ago - timedelta(hours=1),
                "we": NOW - ago,
                "decision": decision,
                "category": category,
                "at": NOW - ago,
            },
        )
    newsletter_id = uid()
    await exec(
        """
        INSERT INTO guard_newsletter_assessments (id, child_user_id,
            connection_id, chat_id, chat_type, timezone, window_start,
            window_end, parent_should_know, summary, reason,
            evidence_message_ids, input_message_ids, model, prompt_version,
            analyzer_version, created_at)
        VALUES (:id, :child, :conn, 'news@newsletter', 'channel',
                'Asia/Jerusalem', :ws, :we, :decision, 'summary', 'reason',
                '[]', '[]', 'gpt-6-luna', 'newsletter-v1', 'av', :at)
        """,
        {
            "id": newsletter_id,
            "child": dana,
            "conn": conn_dana,
            "ws": NOW - timedelta(days=4, hours=1),
            "we": NOW - timedelta(days=4),
            "decision": True,
            "at": NOW - timedelta(days=4),
        },
    )

    # --- Notifications + parent feedback -------------------------------------
    actions: list[tuple[str, str, str, str | None, bool, str | None]] = [
        # (id, kind, status, result, feedback_enabled, incident_id)
        (
            uid(),
            "guard_parent_attention",
            "succeeded",
            '{"sent": true, "provider_message_id": "wamid.ov-1"}',
            True,
            "inc-security-open",
        ),
        (
            uid(),
            "guard_parent_attention",
            "succeeded",
            '{"sent": true, "provider_message_id": "wamid.ov-2"}',
            True,
            "inc-security-esc",
        ),
        (
            uid(),
            "guard_exposure_alert",
            "succeeded",
            '{"sent": true, "provider_message_id": "wamid.ov-3"}',
            True,
            "inc-exposure-1",
        ),
        (uid(), "guard_parent_attention", "pending", None, True, "inc-newsletter-1"),
        (uid(), "guard_parent_attention", "failed", None, True, "inc-boundary"),
    ]
    for action_id, kind, status, result, feedback_enabled, incident_id in actions:
        payload: dict[str, object] = {
            "kind": kind,
            "chat_id": "+972500000004",
            "child_user_id": shay,
            "incident_id": incident_id,
        }
        if feedback_enabled:
            payload["guard_feedback_enabled"] = True
        await exec(
            """
            INSERT INTO scheduled_actions (id, user_id, type, execute_at_utc,
                timezone, status, payload, result, created_at, updated_at,
                executed_at)
            VALUES (:id, :guardian, 'send_bot_message',
                    :execute_at, 'UTC', :status, CAST(:payload AS jsonb),
                    CAST(:result AS jsonb), :created, :created,
                    CASE WHEN :status = 'pending' THEN NULL
                         ELSE :created + interval '30 minutes' END)
            """,
            {
                "id": action_id,
                "guardian": guardian,
                "execute_at": NOW - timedelta(hours=2, minutes=30),
                "status": status,
                "payload": json.dumps(payload),
                "result": result,
                "created": NOW - timedelta(hours=2, minutes=30),
            },
        )
    for action_id, child, guard, rating, ago in (
        (actions[0][0], shay, "security", "helpful", timedelta(hours=1, minutes=30)),
        (actions[2][0], dana, "exposure", "not_helpful", timedelta(days=8)),
    ):
        await exec(
            """
            INSERT INTO guard_parent_feedback (notification_action_id,
                guardian_user_id, child_user_id, guard_type, rating,
                inbound_message_id, created_at, updated_at)
            VALUES (:action, :guardian, :child, :guard, :rating,
                    :inbound, :at, :at)
            """,
            {
                "action": action_id,
                "guardian": guardian,
                "child": child,
                "guard": guard,
                "rating": rating,
                "inbound": f"inbound-{action_id[:8]}",
                "at": NOW - ago,
            },
        )

    # --- AI costs ------------------------------------------------------------
    for provider, operation, model, cost in (
        ("openai", "guard_security", "gpt-5.6-luna", 0.0031),
        ("openai", "guard_exposure", "gpt-5.6-luna", 0.0022),
        ("openai", "guard_newsletter", "gpt-6-luna", 0.0013),
        ("google", "media_video", "gemini-3.5-flash-lite", 0.0004),
        ("modal", "media_audio", "whisper-large-v3", 0.006),
    ):
        await exec(
            """
            INSERT INTO ai_usage_events (invocation_id, child_user_id,
                provider, operation, model, usage_type, prompt_tokens,
                completion_tokens, total_tokens, estimated_cost_usd,
                cost_source, status, duration_ms, created_at)
            VALUES (gen_random_uuid(), :child, :provider, :operation, :model,
                    'tokens', 1500, 300, 1800, :cost, 'measured_usage_priced',
                    'success', 1200.0, :at)
            """,
            {
                "child": shay,
                "provider": provider,
                "operation": operation,
                "model": model,
                "cost": cost,
                "at": NOW - timedelta(hours=2),
            },
        )

    # --- Judge evaluations (agreement matrices) ------------------------------
    # Real assessment ids — the matrix CTE excludes judgments whose
    # assessment row is missing (missing_assessment).
    serialized = json.dumps(
        {
            "monitored_child": {"name": "Shay"},
            "chat": {"type": "group", "name": "Class group"},
            "window": {
                "start": "2026-12-14T09:00:00+00:00",
                "end": "2026-12-14T10:00:00+00:00",
            },
            "messages": [
                {"id": "m1", "sender": "Shay", "text": "first message"},
                {"id": "m2", "sender": "Other", "text": "second message"},
            ],
        }
    )
    matrix_rows = [
        # (guard, assessment_id, analyzer_decision, judge_correction, verdict,
        #  failure_categories, hours_ago) — analyzer_decision matches the
        # seeded assessment row (the matrix reads the assessment decision).
        ("security", a1, True, True, "correct", [], 20),
        ("security", a2, True, True, "correct", [], 22),
        ("security", a3, True, False, "incorrect", ["potential_false_positive"], 23),
        ("security", a4, False, True, "incorrect", ["potential_false_negative"], 22.5),
        ("exposure", exposure_ids[0], True, True, "correct", [], 18),
        ("exposure", exposure_ids[1], True, False, "incorrect", ["potential_false_positive"], 19),
        ("exposure", exposure_ids[4], False, False, "correct", [], 21),
        ("newsletter", newsletter_id, True, True, "correct", [], 16),
    ]
    for (
        guard,
        assessment_id,
        analyzer_decision,
        judge_decision,
        verdict,
        failure_categories,
        hours_ago,
    ) in matrix_rows:
        decision_field = (
            "parent_should_know" if guard != "exposure" else "significant_exposure"
        )
        analyzer_output: dict[str, object] = {decision_field: analyzer_decision}
        if guard == "security":
            analyzer_output["child_role"] = "target"
        if guard == "exposure":
            analyzer_output["category"] = "bullying" if analyzer_decision else None
        await exec(
            """
            INSERT INTO guard_judge_evaluations (id, child_user_id, guard_type,
                assessment_id, serialized_input, analyzer_output,
                analyzer_model, analyzer_prompt_version, analyzer_version,
                analyzer_policy, context_hash, judge_prompt_version,
                configured_judge_model, configured_judge_provider, status,
                judge_result, judge_model, judge_provider, created_at,
                updated_at)
            VALUES (gen_random_uuid(), :child, :guard, :assessment_id,
                    :serialized, CAST(:analyzer_output AS jsonb),
                    'gpt-5.6-luna', 'pv', 'av', 'policy', 'hash',
                    'judge-v5', 'gpt-5.4', 'openai', 'completed',
                    CAST(:judge_result AS jsonb), 'gpt-5.4', 'openai', :at,
                    :at)
            """,
            {
                "child": shay if guard != "exposure" else dana,
                "guard": guard,
                "assessment_id": assessment_id,
                "serialized": serialized,
                "analyzer_output": json.dumps(analyzer_output),
                "judge_result": json.dumps(
                    {
                        "verdict": verdict,
                        "explanation": "judge explanation",
                        "failure_categories": failure_categories,
                        "expected_correction": {
                            "decision": judge_decision,
                            "evidence_message_ids": ["m1"],
                        },
                    }
                ),
                "at": NOW - timedelta(hours=hours_ago),
            },
        )


async def main() -> None:
    container = PostgresContainer("postgres:16-alpine", driver="psycopg")
    container.start()
    url = container.get_connection_url()
    saved = os.environ.get("DATABASE_URL")
    os.environ["DATABASE_URL"] = ""
    try:
        run_migrations(url)
    finally:
        if saved is not None:
            os.environ["DATABASE_URL"] = saved
        else:
            os.environ.pop("DATABASE_URL", None)

    engine = create_async_engine(url)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    await seed(session_factory)

    sessions = InMemoryWaitingListSessionRepository()
    tokens = WaitingListTokenService(sessions)
    session_id, token = await tokens.issue(user_id=ADMIN_USER)

    def runtime() -> GuardJudgeRuntimeConfig:
        return GuardJudgeRuntimeConfig(
            enabled=True,
            sampling_rate=1.0,
            provider="openai",
            model="gpt-5.4",
            reasoning_effort="medium",
            timeout_seconds=60,
            max_retries=1,
            snapshot_retention_days=30,
        )

    judges = GuardJudgesService(
        session_factory=session_factory,
        security=runtime(),
        exposure=runtime(),
        newsletter=runtime(),
        daily_cost_limit_usd=10.0,
    )
    review_sampling = GuardReviewSamplingService(
        session_factory=session_factory,
        policy=GuardReviewSamplingPolicy(ff_rate=0.05),
        security_retention_days=30,
        exposure_retention_days=30,
    )

    # A stand-in activity service (the Guard Overview page is the preview
    # target; the Guard Activity page is not exercised here).
    class _ActivityStub:
        async def list_activity(self, **kwargs):
            return None

    app = FastAPI()
    app.include_router(
        build_guard_operations_router(
            service=_ActivityStub(),  # type: ignore[arg-type]
            token_service=tokens,
            admin_user_ids={ADMIN_USER},
            ops_center_service=OpsCenterService(
                session_factory=session_factory, settings=OpsCenterSettings()
            ),
            ops_health_rules=OpsHealthRules(),
            ops_error_view=OpsErrorView(
                session_factory=session_factory,
                settings=OpsErrorViewSettings(),
            ),
            guard_judges_service=judges,
            guard_review_sampling=review_sampling,
            guard_overview_service=GuardOverviewService(
                session_factory=session_factory
            ),
        )
    )

    print("=" * 70)
    print("Echo Guard Overview — local preview (seeded, real routes)")
    print("=" * 70)
    print("1. Open this link once to set your admin session cookie:")
    print(f"   http://localhost:8766/q/guard/operations/{token}")
    print("2. Then open the product dashboard:")
    print("   http://localhost:8766/debug/guard/overview")
    print("   (Operations Center stays at http://localhost:8766/debug/guard/admin)")
    print(f"   (session id: {session_id})")
    print("=" * 70)
    sys.stdout.flush()

    config = uvicorn.Config(app, host="0.0.0.0", port=8766, log_level="warning")
    server = uvicorn.Server(config)
    try:
        await server.serve()
    finally:
        container.stop()


if __name__ == "__main__":
    asyncio.run(main())
