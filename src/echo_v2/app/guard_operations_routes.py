"""Authenticated Guard Activity telemetry routes + Echo Operations Center."""

from __future__ import annotations

from dataclasses import asdict
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Literal, TypedDict
from uuid import UUID

from fastapi import APIRouter, Cookie, HTTPException, Path, Query
from fastapi.encoders import jsonable_encoder
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from pydantic import BaseModel, model_validator

from echo_v2.app.guard_admin_dashboard_page import ADMIN_DASHBOARD_PAGE
from echo_v2.app.guard_glide_quality_page import GUARD_GLIDE_QUALITY_PAGE
from echo_v2.app.guard_operations_page import GUARD_ACTIVITY_PAGE
from echo_v2.app.guard_overview_page import GUARD_OVERVIEW_PAGE
from echo_v2.services.guard_cognitive_taxonomy import COGNITIVE_JUDGE_STAGE_KEYS
from echo_v2.services.guard_glide_studies import GuardGlideStudyService
from echo_v2.services.guard_incident_review_service import GuardIncidentReviewService
from echo_v2.services.guard_judges_service import (
    GUARD_COGNITIVE_JUDGE_EXCLUSION_REASONS,
    GUARD_JUDGE_EXCLUSION_REASONS,
    GUARD_JUDGE_PERIODS,
    GuardJudgesService,
)
from echo_v2.services.guard_overview_service import (
    DEFAULT_PERIOD as GUARD_OVERVIEW_DEFAULT_PERIOD,
)
from echo_v2.services.guard_overview_service import (
    GUARD_OVERVIEW_CATEGORY_GROUPS,
    GUARD_OVERVIEW_CATEGORY_VALUES,
    GUARD_OVERVIEW_COGNITIVE_METRICS,
    GUARD_OVERVIEW_FAILURE_STATUSES,
    GUARD_OVERVIEW_PERIODS,
    GuardOverviewService,
)
from echo_v2.services.guard_quality_estimation import (
    GUARD_QUALITY_DEFAULT_PERIOD,
    GuardQualityEstimationService,
)
from echo_v2.services.guard_regression_candidates import (
    GuardRegressionCandidatesService,
)
from echo_v2.services.guard_review_sampling import GuardReviewSamplingService
from echo_v2.services.guard_simple_telemetry_service import GuardSimpleTelemetryService
from echo_v2.services.ops_center_service import (
    DEFAULT_PERIOD,
    PERIOD_SECONDS,
    SUPPORTED_PERIODS,
    OpsCenterService,
    period_since,
)
from echo_v2.services.ops_error_view import OpsErrorView
from echo_v2.services.ops_health_rules import OpsHealthRules
from echo_v2.services.waiting_list_token_service import WaitingListTokenService

_SESSION_COOKIE = "wls"


class _ReviewQueueFilters(TypedDict, total=False):
    analyzer_prompt_version: str
    judge_prompt_version: str
    since: datetime


class GuardCognitiveStageCorrectionRequest(BaseModel):
    """One human-confirmed cognitive stage correction on a review event.

    ``stage`` is one of the cognitive feedback stages (identity, reality,
    mode, harm_identification, severity, likelihood, evidence, final);
    ``harm_id`` scopes the per-harm stages (severity, likelihood) to
    their situation-local harm; ``expected`` carries the human-confirmed
    expectation for that stage.
    """

    stage: Literal[
        "identity",
        "reality",
        "mode",
        "harm_identification",
        "severity",
        "likelihood",
        "evidence",
        "final",
    ]
    harm_id: str | None = None
    expected: dict[str, Any]


class GuardGroundTruthRequest(BaseModel):
    """Explicit human ground truth on a review event.

    Required for ``both_incorrect``; for the other verdicts an
    authoritative correction recorded as a new review event (the only
    correction path — approvals never carry ground truth). The auxiliary
    labels follow the analyzer contracts: the harm ``category`` (all
    three guard types, positive decisions only) and the Security-only
    ``child_role``. Cognitive (situation-level) reviews carry the
    three-valued ``alert``/``no_alert``/``review`` situation decision
    instead of the binary one, no auxiliary labels, and OPTIONAL
    per-stage human-confirmed corrections.
    """

    decision: bool | Literal["alert", "no_alert", "review"]
    category: str | None = None
    child_role: str | None = None
    stage_corrections: list[GuardCognitiveStageCorrectionRequest] | None = None


class GuardJudgeHumanReviewRequest(BaseModel):
    verdict: Literal[
        "analyzer_correct",
        "judge_correct",
        "both_incorrect",
        "insufficient_information",
    ]
    ground_truth: GuardGroundTruthRequest | None = None

    @model_validator(mode="after")
    def _validate_ground_truth_pairing(self) -> GuardJudgeHumanReviewRequest:
        if self.verdict == "both_incorrect" and self.ground_truth is None:
            raise ValueError("both_incorrect requires explicit ground truth")
        if self.verdict == "insufficient_information" and self.ground_truth is not None:
            raise ValueError("insufficient_information carries no ground truth")
        return self


class GuardRegressionCandidateDecisionRequest(BaseModel):
    decision: Literal["approved", "rejected"]
    note: str | None = None


class GuardIncidentReviewCorrections(BaseModel):
    """Independent structured corrections on one incident review.

    Every field is optional and corrected independently — multiple
    corrections within one review are the norm. Category and child role
    ride into the effective candidate ground truth; severity,
    likelihood, reality, communication mode, expected policy decision,
    evidence selection and situation understanding are persisted as
    review detail (and, for Cognitive assessments, become the cognitive
    candidate's stage expectations).
    """

    category: str | None = None
    severity: str | None = None
    likelihood: str | None = None
    child_role: str | None = None
    reality: (
        Literal["occurred", "ongoing", "planned", "hypothetical", "unclear"] | None
    ) = None
    communication_mode: (
        Literal["literal", "joking", "exaggeration", "sarcasm", "unclear"] | None
    ) = None
    expected_policy_decision: Literal["alert", "no_alert", "review"] | None = None
    evidence_message_ids: list[str] | None = None
    situation_understanding: str | None = None


class GuardIncidentReviewRequest(BaseModel):
    """One operator incident review submission (appends to the history)."""

    assessment_id: str
    verdict: Literal[
        "correct_alert", "false_positive", "correct_alert_needs_improvement"
    ]
    ground_truth: GuardGroundTruthRequest | None = None
    corrections: GuardIncidentReviewCorrections | None = None
    feedback_text: str | None = None


class GuardReviewSampleLabelRequest(BaseModel):
    """A blind representative review label.

    The binary ``label`` is the only estimation input (PPI stays strictly
    binary). The OPTIONAL auxiliary labels — Security ``category`` +
    ``child_role``, Exposure/Newsletter ``category`` — are explicitly
    human-validated supplementary labels captured before the reveal; they
    feed regression candidates only, never the quality estimates.
    """

    label: Literal[
        "true", "false", "alert", "no_alert", "review", "insufficient_information"
    ]
    category: str | None = None
    child_role: str | None = None


def _headers() -> dict[str, str]:
    return {
        "Cache-Control": "no-store",
        "Referrer-Policy": "no-referrer",
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": (
            "default-src 'self'; script-src 'unsafe-inline'; "
            "style-src 'unsafe-inline'; connect-src 'self'"
        ),
    }


def build_guard_operations_router(
    *,
    service: GuardSimpleTelemetryService,
    token_service: WaitingListTokenService,
    admin_user_ids: set[str] | frozenset[str] = frozenset(),
    ops_center_service: OpsCenterService | None = None,
    ops_health_rules: OpsHealthRules | None = None,
    ops_error_view: OpsErrorView | None = None,
    guard_judges_service: GuardJudgesService | None = None,
    guard_review_sampling: GuardReviewSamplingService | None = None,
    guard_overview_service: GuardOverviewService | None = None,
    guard_regression_candidates: GuardRegressionCandidatesService | None = None,
    guard_quality_estimation: GuardQualityEstimationService | None = None,
    guard_glide_studies: GuardGlideStudyService | None = None,
    incident_review_service: GuardIncidentReviewService | None = None,
) -> APIRouter:
    router = APIRouter()

    @router.get("/q/guard/operations/{token}")
    async def operations_token_exchange(token: str) -> Response:
        resolved = await token_service.resolve(token)
        if resolved is None:
            return HTMLResponse(
                content="Guard Activity link expired", headers=_headers()
            )
        response = RedirectResponse(
            url="/debug/guard/operations", status_code=303, headers=_headers()
        )
        response.set_cookie(
            key=_SESSION_COOKIE,
            value=resolved.session_id,
            max_age=172800,
            httponly=True,
            secure=True,
            samesite="lax",
            path="/api",
        )
        return response

    @router.get("/debug/guard/operations", response_class=HTMLResponse)
    async def operations_page() -> HTMLResponse:
        return HTMLResponse(content=GUARD_ACTIVITY_PAGE, headers=_headers())

    @router.get("/debug/guard/admin", response_class=HTMLResponse)
    async def admin_page() -> HTMLResponse:
        return HTMLResponse(content=ADMIN_DASHBOARD_PAGE, headers=_headers())

    @router.get("/debug/guard/overview", response_class=HTMLResponse)
    async def overview_page() -> HTMLResponse:
        return HTMLResponse(content=GUARD_OVERVIEW_PAGE, headers=_headers())

    @router.get("/debug/guard/quality", response_class=HTMLResponse)
    async def glide_quality_page() -> HTMLResponse:
        return HTMLResponse(content=GUARD_GLIDE_QUALITY_PAGE, headers=_headers())

    @router.get("/api/debug/guard/admin/glide-quality")
    async def admin_glide_quality(
        wls: str | None = Cookie(default=None, alias=_SESSION_COOKIE),
        guard_type: Literal["cognitive", "newsletter"] = Query(),
        period: str = Query(default=GUARD_QUALITY_DEFAULT_PERIOD),
    ) -> JSONResponse:
        await _require_admin(wls)
        if guard_quality_estimation is None:
            raise HTTPException(
                status_code=503, detail="quality estimation unavailable"
            )
        if period not in GUARD_OVERVIEW_PERIODS:
            raise HTTPException(status_code=422, detail="invalid period")
        prompt_version = None
        if guard_type == "newsletter":
            from echo_v2.services.guard_newsletter_v2 import (
                NEWSLETTER_V2_PROMPT_VERSION,
            )

            prompt_version = NEWSLETTER_V2_PROMPT_VERSION
        try:
            result = await guard_quality_estimation.glide_estimates(
                period=period,
                guard_type=guard_type,
                analyzer_prompt_version=prompt_version,
            )
        except ModuleNotFoundError as exc:
            raise HTTPException(status_code=503, detail="GLIDE unavailable") from exc
        return JSONResponse(content=jsonable_encoder(result), headers=_headers())

    @router.get("/api/debug/guard/admin/glide-studies")
    async def admin_glide_studies(
        wls: str | None = Cookie(default=None, alias=_SESSION_COOKIE),
        guard_type: Literal["cognitive", "newsletter"] = Query(),
    ) -> JSONResponse:
        await _require_admin(wls)
        if guard_glide_studies is None:
            raise HTTPException(status_code=503, detail="GLIDE studies unavailable")
        result = await guard_glide_studies.status(guard_type)
        return JSONResponse(content=jsonable_encoder(result), headers=_headers())

    @router.get("/api/debug/guard/admin/overview")
    async def admin_guard_overview(
        wls: str | None = Cookie(default=None, alias=_SESSION_COOKIE),
        period: str = Query(default=GUARD_OVERVIEW_DEFAULT_PERIOD),
    ) -> JSONResponse:
        await _require_admin(wls)
        if guard_overview_service is None:
            raise HTTPException(status_code=503, detail="guard overview unavailable")
        if period not in GUARD_OVERVIEW_PERIODS:
            raise HTTPException(status_code=422, detail="invalid time range")
        result = await guard_overview_service.overview(period=period)
        return JSONResponse(content=jsonable_encoder(result), headers=_headers())

    @router.get("/api/debug/guard/admin/overview/incidents")
    async def admin_guard_overview_incidents(
        wls: str | None = Cookie(default=None, alias=_SESSION_COOKIE),
        alert_type: str | None = Query(default=None),
        status: str | None = Query(default=None),
        category: str | None = Query(default=None, max_length=40),
        category_group: str | None = Query(default=None, max_length=40),
        window: str = Query(default="all"),
        limit: int = Query(default=50, ge=1, le=100),
        before_created_at: datetime | None = None,
        before_id: str | None = Query(default=None, max_length=64),
    ) -> JSONResponse:
        await _require_admin(wls)
        if guard_overview_service is None:
            raise HTTPException(status_code=503, detail="guard overview unavailable")
        if alert_type not in (None, "security", "exposure", "newsletter"):
            raise HTTPException(status_code=422, detail="invalid alert type")
        if status not in (None, "open", "closed"):
            raise HTTPException(status_code=422, detail="invalid incident status")
        if window not in ("today", "24h", "7d", "30d", "all"):
            raise HTTPException(status_code=422, detail="invalid incident window")
        if category is not None and category not in (GUARD_OVERVIEW_CATEGORY_VALUES):
            raise HTTPException(status_code=422, detail="invalid incident category")
        if category_group is not None and category_group not in (
            GUARD_OVERVIEW_CATEGORY_GROUPS
        ):
            raise HTTPException(
                status_code=422, detail="invalid incident category group"
            )
        if (before_created_at is None) != (before_id is None):
            raise HTTPException(status_code=422, detail="invalid incident cursor")
        result = await guard_overview_service.list_incidents(
            alert_type=alert_type,
            status=status,
            category=category,
            category_group=category_group,
            window=window,
            limit=limit,
            before_created_at=before_created_at,
            before_id=before_id,
        )
        return JSONResponse(content=jsonable_encoder(result), headers=_headers())

    @router.get("/api/debug/guard/admin/overview/incidents/{incident_id}")
    async def admin_guard_overview_incident_detail(
        wls: str | None = Cookie(default=None, alias=_SESSION_COOKIE),
        incident_id: str = Path(max_length=64),
    ) -> JSONResponse:
        reviewer_user_id = await _require_admin(wls)
        if guard_overview_service is None:
            raise HTTPException(status_code=503, detail="guard overview unavailable")
        result = await guard_overview_service.incident_detail(incident_id=incident_id)
        if result is None:
            raise HTTPException(status_code=404, detail="incident not found")
        if guard_review_sampling is not None:
            await guard_review_sampling.record_cognitive_exposure(
                assessment_ids=[
                    str(item["id"])
                    for item in result.get("assessments", [])
                    if item.get("id")
                ],
                reviewer_user_id=reviewer_user_id,
            )
        return JSONResponse(content=jsonable_encoder(result), headers=_headers())

    @router.post("/api/debug/guard/admin/overview/incidents/{incident_id}/review")
    async def admin_guard_overview_incident_review(
        body: GuardIncidentReviewRequest,
        incident_id: str = Path(max_length=64),
        wls: str | None = Cookie(default=None, alias=_SESSION_COOKIE),
    ) -> JSONResponse:
        reviewer_user_id = await _require_admin(wls)
        if incident_review_service is None or guard_overview_service is None:
            raise HTTPException(status_code=503, detail="incident reviews unavailable")
        try:
            # ONE transaction (the representative-review pattern): the
            # review event, its snapshot and the regression-candidate
            # reconciliation — including the durable supersession of any
            # approval the new review invalidates — commit atomically.
            async with incident_review_service.session_factory() as session:
                result = await incident_review_service.record_review(
                    incident_id=incident_id,
                    assessment_id=body.assessment_id,
                    reviewer_user_id=reviewer_user_id,
                    verdict=body.verdict,
                    ground_truth=(
                        body.ground_truth.model_dump() if body.ground_truth else None
                    ),
                    corrections=(
                        body.corrections.model_dump(exclude_none=True)
                        if body.corrections
                        else None
                    ),
                    feedback_text=body.feedback_text,
                    session=session,
                )
                await session.commit()
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        if result is None:
            raise HTTPException(status_code=404, detail="incident not found")
        return JSONResponse(content=jsonable_encoder(result), headers=_headers())

    @router.get("/api/debug/guard/admin/overview/incidents/{incident_id}/review")
    async def admin_guard_overview_incident_review_history(
        incident_id: str = Path(max_length=64),
        wls: str | None = Cookie(default=None, alias=_SESSION_COOKIE),
        assessment_id: str = Query(default=None, max_length=64),
    ) -> JSONResponse:
        await _require_admin(wls)
        if incident_review_service is None:
            raise HTTPException(status_code=503, detail="incident reviews unavailable")
        if not assessment_id:
            raise HTTPException(status_code=422, detail="assessment_id is required")
        result = await incident_review_service.review_history(
            incident_id=incident_id, assessment_id=assessment_id
        )
        if result is None:
            raise HTTPException(status_code=404, detail="no review recorded")
        return JSONResponse(content=jsonable_encoder(result), headers=_headers())

    @router.get("/api/debug/guard/admin/overview/cognitive-metric")
    async def admin_guard_overview_cognitive_metric(
        metric: str,
        wls: str | None = Cookie(default=None, alias=_SESSION_COOKIE),
        window: str = Query(default="24h"),
        limit: int = Query(default=50, ge=1, le=100),
        offset: int = Query(default=0, ge=0),
    ) -> JSONResponse:
        reviewer_user_id = await _require_admin(wls)
        if guard_overview_service is None:
            raise HTTPException(status_code=503, detail="guard overview unavailable")
        if (
            metric not in GUARD_OVERVIEW_COGNITIVE_METRICS
            or window not in GUARD_OVERVIEW_PERIODS
        ):
            raise HTTPException(
                status_code=422, detail="invalid cognitive metric or window"
            )
        try:
            result = await guard_overview_service.list_cognitive_metric(
                metric=metric, window=window, limit=limit, offset=offset
            )
        except ValueError as exc:
            raise HTTPException(
                status_code=422, detail="cognitive metric unavailable"
            ) from exc
        if guard_review_sampling is not None:
            await guard_review_sampling.record_cognitive_exposure(
                assessment_ids=[
                    str(item["assessment_id"])
                    for item in result.get("items", [])
                    if item.get("assessment_id")
                ],
                reviewer_user_id=reviewer_user_id,
            )
        return JSONResponse(content=jsonable_encoder(result), headers=_headers())

    @router.get("/api/debug/guard/admin/overview/technical-failures")
    async def admin_guard_overview_technical_failures(
        wls: str | None = Cookie(default=None, alias=_SESSION_COOKIE),
        status: str | None = Query(default=None),
        window: str = Query(default="all"),
        limit: int = Query(default=50, ge=1, le=100),
        before_last_failed_at: datetime | None = None,
        before_ref: str | None = Query(default=None, max_length=200),
    ) -> JSONResponse:
        await _require_admin(wls)
        if guard_overview_service is None:
            raise HTTPException(status_code=503, detail="guard overview unavailable")
        if status is not None and status not in GUARD_OVERVIEW_FAILURE_STATUSES:
            raise HTTPException(status_code=422, detail="invalid failure status")
        if window not in ("today", "24h", "7d", "30d", "all"):
            raise HTTPException(status_code=422, detail="invalid failure window")
        if (before_last_failed_at is None) != (before_ref is None):
            raise HTTPException(status_code=422, detail="invalid failure cursor")
        result = await guard_overview_service.list_technical_failures(
            status=status,
            window=window,
            limit=limit,
            before_last_failed_at=before_last_failed_at,
            before_ref=before_ref,
        )
        return JSONResponse(content=jsonable_encoder(result), headers=_headers())

    @router.get("/api/debug/guard/admin/overview/human-feedback")
    async def admin_guard_overview_human_feedback(
        wls: str | None = Cookie(default=None, alias=_SESSION_COOKIE),
        classification: str | None = Query(default=None),
        stage: str | None = Query(default=None, max_length=32),
        source: str | None = Query(default=None),
        level: str | None = Query(default=None),
        window: str = Query(default="all"),
        limit: int = Query(default=50, ge=1, le=100),
        before_reviewed_at: datetime | None = None,
        before_unit_id: str | None = Query(default=None, max_length=128),
    ) -> JSONResponse:
        """Reviewed human-feedback units (the learning section drill-down).

        The same deduplicated units behind the section's counts: the
        clicked count always equals the listed total. Human-confirmed
        analyzer correctness only — never judge opinions, never parent
        usefulness, never a representative sample. ``level`` separates
        the situation-level reviews from the batch-level incident
        reviews (never mixed into one count).
        """
        await _require_admin(wls)
        if guard_overview_service is None:
            raise HTTPException(status_code=503, detail="guard overview unavailable")
        if classification not in (
            None,
            "confirmed_correct",
            "confirmed_false_positive",
            "confirmed_false_negative",
            "insufficient_information",
            "incident_alert_confirmed",
            "incident_false_positive",
        ):
            raise HTTPException(status_code=422, detail="invalid classification")
        if source not in (None, "cognitive_judge", "incident_review"):
            raise HTTPException(status_code=422, detail="invalid feedback source")
        if level not in (None, "situation", "incident"):
            raise HTTPException(status_code=422, detail="invalid feedback level")
        if stage is not None and stage not in (
            "identity",
            "reality",
            "mode",
            "harm_identification",
            "severity",
            "likelihood",
            "evidence",
            "final",
            "any",
        ):
            raise HTTPException(status_code=422, detail="invalid feedback stage")
        if window not in ("today", "24h", "7d", "30d", "all"):
            raise HTTPException(status_code=422, detail="invalid feedback window")
        if (before_reviewed_at is None) != (before_unit_id is None):
            raise HTTPException(status_code=422, detail="invalid feedback cursor")
        try:
            result = await guard_overview_service.list_human_feedback(
                classification=classification,
                stage=stage,
                source=source,
                level=level,
                window=window,
                limit=limit,
                before_reviewed_at=before_reviewed_at,
                before_unit_id=before_unit_id,
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return JSONResponse(content=jsonable_encoder(result), headers=_headers())

    @router.get("/api/debug/guard/admin/overview/parent-feedback")
    async def admin_guard_overview_parent_feedback(
        wls: str | None = Cookie(default=None, alias=_SESSION_COOKIE),
        rating: str | None = Query(default=None),
        window: str = Query(default="all"),
        limit: int = Query(default=50, ge=1, le=100),
        before_created_at: datetime | None = None,
        before_key: str | None = Query(default=None, max_length=128),
    ) -> JSONResponse:
        """Parent helpful/not-helpful feedback records (drill-down).

        Parent-perceived notification usefulness — never analyzer
        correctness, never ground truth, never a quality-estimation
        input. Records with a resolvable incident open the shared
        incident investigation (conversation, analyzer outputs, the
        actual notification, the Cognitive Judge evaluation and the
        operator review form).
        """
        await _require_admin(wls)
        if guard_overview_service is None:
            raise HTTPException(status_code=503, detail="guard overview unavailable")
        if rating not in (None, "helpful", "not_helpful"):
            raise HTTPException(status_code=422, detail="invalid feedback rating")
        if window not in ("today", "24h", "7d", "30d", "all"):
            raise HTTPException(status_code=422, detail="invalid feedback window")
        if (before_created_at is None) != (before_key is None):
            raise HTTPException(status_code=422, detail="invalid feedback cursor")
        try:
            result = await guard_overview_service.list_parent_feedback(
                rating=rating,
                window=window,
                limit=limit,
                before_created_at=before_created_at,
                before_key=before_key,
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return JSONResponse(content=jsonable_encoder(result), headers=_headers())

    async def _require_admin(
        wls: str | None,
    ) -> str:
        if wls is None or ops_center_service is None:
            raise HTTPException(status_code=401, detail="admin access required")
        resolved = await token_service.resolve_session(wls)
        if resolved is None or resolved.user_id not in admin_user_ids:
            raise HTTPException(status_code=401, detail="admin access required")
        return resolved.user_id

    @router.get("/api/debug/guard/admin")
    async def admin_data(
        wls: str | None = Cookie(default=None, alias=_SESSION_COOKIE),
        period: str = Query(default=DEFAULT_PERIOD),
        provider: str = Query(default="all"),
        worker_id: str | None = Query(default=None),
        user_id: str | None = Query(default=None),
    ) -> JSONResponse:
        await _require_admin(wls)
        if ops_center_service is None:
            raise HTTPException(status_code=503, detail="ops center unavailable")
        snapshot = await ops_center_service.snapshot(
            period=period if period in SUPPORTED_PERIODS else DEFAULT_PERIOD,
            provider=provider,
            worker_id=worker_id,
            user_id=user_id,
        )
        if guard_glide_studies is not None:
            snapshot["glide_drift"] = await guard_glide_studies.attention()
        if ops_health_rules is not None:
            snapshot["health"] = ops_health_rules.evaluate(snapshot)
        return JSONResponse(
            content=jsonable_encoder(snapshot),
            headers=_headers(),
        )

    @router.get("/api/debug/guard/admin/live-analyzer-queue")
    async def admin_live_analyzer_queue(
        wls: str | None = Cookie(default=None, alias=_SESSION_COOKIE),
    ) -> JSONResponse:
        await _require_admin(wls)
        if ops_center_service is None:
            raise HTTPException(status_code=503, detail="ops center unavailable")
        return JSONResponse(
            content=jsonable_encoder(await ops_center_service.live_analyzer_queue()),
            headers=_headers(),
        )

    @router.get("/api/debug/guard/admin/judges")
    async def admin_guard_judges(
        wls: str | None = Cookie(default=None, alias=_SESSION_COOKIE),
        period: str = Query(default="24h"),
        guard_type: str | None = Query(default=None),
        verdict: str | None = Query(default=None),
        failure_category: str | None = Query(default=None),
    ) -> JSONResponse:
        await _require_admin(wls)
        if guard_judges_service is None:
            raise HTTPException(status_code=503, detail="Guard judges unavailable")
        if period not in GUARD_JUDGE_PERIODS:
            raise HTTPException(status_code=422, detail="invalid time range")
        if guard_type not in (None, "security", "exposure", "newsletter"):
            raise HTTPException(status_code=422, detail="invalid guard type")
        if verdict not in (None, "incorrect", "uncertain"):
            raise HTTPException(status_code=422, detail="invalid judge verdict")
        snapshot = await guard_judges_service.snapshot(
            period=period,
            guard_type=guard_type,
            verdict=verdict,
            failure_category=failure_category,
        )
        return JSONResponse(content=jsonable_encoder(snapshot), headers=_headers())

    @router.get("/api/debug/guard/admin/judge-agreement")
    async def admin_judge_agreement(
        wls: str | None = Cookie(default=None, alias=_SESSION_COOKIE),
        period: str = Query(default="24h"),
        guard_type: str | None = Query(default=None),
        verdict: str | None = Query(default=None),
        failure_category: str | None = Query(default=None, max_length=80),
        analyzer_mode: str | None = Query(default=None, max_length=16),
    ) -> JSONResponse:
        await _require_admin(wls)
        if guard_judges_service is None:
            raise HTTPException(status_code=503, detail="Guard judges unavailable")
        if period not in GUARD_JUDGE_PERIODS:
            raise HTTPException(status_code=422, detail="invalid time range")
        if guard_type not in (None, "security", "exposure", "newsletter"):
            raise HTTPException(status_code=422, detail="invalid guard type")
        if verdict not in (None, "correct", "incorrect", "uncertain"):
            raise HTTPException(status_code=422, detail="invalid judge verdict")
        if analyzer_mode not in (None, "legacy", "universal"):
            raise HTTPException(status_code=422, detail="invalid analyzer mode")
        result = await guard_judges_service.agreement_matrix(
            period=period,
            guard_type=guard_type,
            verdict=verdict,
            failure_category=failure_category,
            analyzer_mode=analyzer_mode,
        )
        return JSONResponse(content=jsonable_encoder(result), headers=_headers())

    @router.get("/api/debug/guard/admin/cognitive-judge-agreement")
    async def admin_cognitive_judge_agreement(
        wls: str | None = Cookie(default=None, alias=_SESSION_COOKIE),
        period: str = Query(default="24h"),
    ) -> JSONResponse:
        """The situation-level Cognitive Analyzer–Judge agreement matrix.

        Isolated from the binary judge populations: three decision
        outcomes (alert / no_alert / review) at situation level, per-
        stage agreement rates with drill-downs, and technical-failure /
        pending exclusions reported separately — never counted as
        disagreement. Agreement is analyzer–judge agreement, not
        accuracy.
        """
        await _require_admin(wls)
        if guard_judges_service is None:
            raise HTTPException(status_code=503, detail="Guard judges unavailable")
        if period not in GUARD_JUDGE_PERIODS:
            raise HTTPException(status_code=422, detail="invalid time range")
        result = await guard_judges_service.cognitive_agreement_matrix(period=period)
        return JSONResponse(content=jsonable_encoder(result), headers=_headers())

    @router.get("/api/debug/guard/admin/judge-evaluations")
    async def admin_judge_evaluations(
        wls: str | None = Cookie(default=None, alias=_SESSION_COOKIE),
        period: str = Query(default="24h"),
        guard_type: str | None = Query(default=None),
        verdict: str | None = Query(default=None),
        failure_category: str | None = Query(default=None, max_length=80),
        analyzer_mode: str | None = Query(default=None, max_length=16),
        potential_category: str | None = Query(default=None),
        analyzer_decision: str | None = Query(default=None),
        judge_decision: str | None = Query(default=None),
        exclusion_reason: str | None = Query(default=None, max_length=40),
        stage: str | None = Query(default=None, max_length=32),
        limit: int = Query(default=50, ge=1, le=100),
        before_created_at: datetime | None = None,
        before_id: UUID | None = None,
    ) -> JSONResponse:
        reviewer_user_id = await _require_admin(wls)
        if guard_judges_service is None:
            raise HTTPException(status_code=503, detail="Guard judges unavailable")
        if period not in GUARD_JUDGE_PERIODS:
            raise HTTPException(status_code=422, detail="invalid time range")
        if guard_type not in (
            None,
            "security",
            "exposure",
            "newsletter",
            "cognitive",
        ):
            raise HTTPException(status_code=422, detail="invalid guard type")
        if verdict not in (None, "correct", "incorrect", "uncertain"):
            raise HTTPException(status_code=422, detail="invalid judge verdict")
        if analyzer_mode not in (None, "legacy", "universal"):
            raise HTTPException(status_code=422, detail="invalid analyzer mode")
        if potential_category not in (
            None,
            "potential_false_negative",
            "potential_false_positive",
        ):
            raise HTTPException(status_code=422, detail="invalid potential category")
        if (before_created_at is None) != (before_id is None):
            raise HTTPException(status_code=422, detail="invalid evaluation cursor")
        if guard_type == "cognitive":
            # Situation-level population: three-valued decisions, the
            # per-stage disagreement drill and the cognitive exclusion
            # set; the binary-only filters are rejected.
            if (
                verdict is not None
                or failure_category is not None
                or analyzer_mode is not None
                or potential_category is not None
            ):
                raise HTTPException(
                    status_code=422,
                    detail="binary judge filters do not apply to cognitive evaluations",
                )
            if analyzer_decision not in (None, "alert", "no_alert", "review"):
                raise HTTPException(
                    status_code=422, detail="invalid cognitive analyzer decision"
                )
            if judge_decision not in (None, "alert", "no_alert", "review"):
                raise HTTPException(
                    status_code=422, detail="invalid cognitive judge decision"
                )
            if exclusion_reason is not None and exclusion_reason not in (
                GUARD_COGNITIVE_JUDGE_EXCLUSION_REASONS
            ):
                raise HTTPException(
                    status_code=422, detail="invalid cognitive exclusion reason"
                )
            if stage is not None and stage not in COGNITIVE_JUDGE_STAGE_KEYS:
                raise HTTPException(status_code=422, detail="invalid cognitive stage")
            result = await guard_judges_service.cognitive_evaluations(
                period=period,
                analyzer_decision=analyzer_decision,
                judge_decision=judge_decision,
                stage=stage,
                exclusion_reason=exclusion_reason,
                limit=limit,
                before_created_at=before_created_at,
                before_id=str(before_id) if before_id is not None else None,
            )
            if guard_review_sampling is not None:
                await guard_review_sampling.record_cognitive_exposure(
                    assessment_ids=[
                        str(item["assessment_id"])
                        for item in result.get("items", [])
                        if item.get("assessment_id")
                    ],
                    reviewer_user_id=reviewer_user_id,
                )
            return JSONResponse(content=jsonable_encoder(result), headers=_headers())
        if stage is not None:
            raise HTTPException(
                status_code=422, detail="stage filter requires cognitive"
            )
        if analyzer_decision not in (None, "true", "false", "null"):
            raise HTTPException(status_code=422, detail="invalid analyzer decision")
        if judge_decision not in (None, "true", "false", "null"):
            raise HTTPException(status_code=422, detail="invalid judge decision")
        if exclusion_reason is not None and exclusion_reason not in (
            GUARD_JUDGE_EXCLUSION_REASONS
        ):
            raise HTTPException(status_code=422, detail="invalid exclusion reason")
        result = await guard_judges_service.evaluations(
            period=period,
            guard_type=guard_type,
            verdict=verdict,
            failure_category=failure_category,
            analyzer_mode=analyzer_mode,
            potential_category=potential_category,
            analyzer_decision=analyzer_decision,
            judge_decision=judge_decision,
            exclusion_reason=exclusion_reason,
            limit=limit,
            before_created_at=before_created_at,
            before_id=str(before_id) if before_id is not None else None,
        )
        return JSONResponse(content=jsonable_encoder(result), headers=_headers())

    @router.get("/api/debug/guard/admin/judge-evaluations/{evaluation_id}")
    async def admin_judge_evaluation_detail(
        evaluation_id: UUID,
        wls: str | None = Cookie(default=None, alias=_SESSION_COOKIE),
    ) -> JSONResponse:
        reviewer_user_id = await _require_admin(wls)
        if guard_judges_service is None:
            raise HTTPException(status_code=503, detail="Guard judges unavailable")
        result = await guard_judges_service.evaluation_detail(
            evaluation_id=str(evaluation_id), reviewer_user_id=reviewer_user_id
        )
        if result is None:
            raise HTTPException(
                status_code=404,
                detail="evaluation snapshot unavailable (expired or deleted)",
            )
        return JSONResponse(content=jsonable_encoder(result), headers=_headers())

    @router.post("/api/debug/guard/admin/judge-evaluations/{evaluation_id}/review")
    async def admin_judge_evaluation_review(
        evaluation_id: UUID,
        body: GuardJudgeHumanReviewRequest,
        wls: str | None = Cookie(default=None, alias=_SESSION_COOKIE),
    ) -> JSONResponse:
        reviewer_user_id = await _require_admin(wls)
        if guard_judges_service is None:
            raise HTTPException(status_code=503, detail="Guard judges unavailable")
        try:
            saved = await guard_judges_service.record_human_review(
                evaluation_id=str(evaluation_id),
                reviewer_user_id=reviewer_user_id,
                human_verdict=body.verdict,
                ground_truth=(
                    body.ground_truth.model_dump() if body.ground_truth else None
                ),
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        if not saved:
            raise HTTPException(
                status_code=404,
                detail="evaluation snapshot unavailable (expired or deleted)",
            )
        # Synchronous candidate outcome: derive the regression-candidate
        # state for this evaluation immediately after the submission, and
        # durably invalidate any approval the new event superseded (so a
        # superseded approval can never become exportable again through
        # later evaluation expiry).
        candidate = None
        if guard_regression_candidates is not None:
            candidate = await guard_regression_candidates.process_submission(
                str(evaluation_id)
            )
        return JSONResponse(
            content={
                "saved": True,
                "human_verdict": body.verdict,
                "candidate": candidate,
            },
            headers=_headers(),
        )

    @router.get("/api/debug/guard/admin/regression-candidates")
    async def admin_regression_candidates(
        wls: str | None = Cookie(default=None, alias=_SESSION_COOKIE),
        guard_type: str | None = Query(default=None),
        status: str | None = Query(default=None),
        source: str | None = Query(default=None),
        population: str | None = Query(default=None),
        limit: int = Query(default=50, ge=1, le=100),
        before_reviewed_at: datetime | None = None,
        before_evaluation_id: UUID | None = None,
    ) -> JSONResponse:
        await _require_admin(wls)
        if guard_regression_candidates is None:
            raise HTTPException(
                status_code=503, detail="regression candidates unavailable"
            )
        if guard_type not in (None, "security", "exposure", "newsletter", "cognitive"):
            raise HTTPException(status_code=422, detail="invalid guard type")
        if status not in (
            None,
            "awaiting_approval",
            "approved",
            "conflict",
            "in_gold",
            "rejected",
            "no_candidate",
            "unavailable",
        ):
            raise HTTPException(status_code=422, detail="invalid candidate status")
        if source not in (
            None,
            "investigation",
            "representative",
            "incident_review",
            "cognitive_judge",
        ):
            raise HTTPException(status_code=422, detail="invalid candidate source")
        if population not in (None, "current", "legacy"):
            raise HTTPException(status_code=422, detail="invalid candidate population")
        if population is not None and guard_type is not None:
            raise HTTPException(
                status_code=422,
                detail="population and guard_type filters are mutually exclusive",
            )
        if (before_reviewed_at is None) != (before_evaluation_id is None):
            raise HTTPException(status_code=422, detail="invalid candidate cursor")
        try:
            result = await guard_regression_candidates.list_candidates(
                guard_type=guard_type,
                status=status,
                source=source,
                population=population,
                limit=limit,
                before_reviewed_at=before_reviewed_at,
                before_evaluation_id=(
                    str(before_evaluation_id) if before_evaluation_id else None
                ),
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        result["decisions_enabled"] = guard_regression_candidates.decisions_enabled
        return JSONResponse(content=jsonable_encoder(result), headers=_headers())

    @router.get("/api/debug/guard/admin/regression-candidates/{evaluation_id}")
    async def admin_regression_candidate_detail(
        evaluation_id: UUID,
        wls: str | None = Cookie(default=None, alias=_SESSION_COOKIE),
    ) -> JSONResponse:
        await _require_admin(wls)
        if guard_regression_candidates is None:
            raise HTTPException(
                status_code=503, detail="regression candidates unavailable"
            )
        result = await guard_regression_candidates.candidate_detail(str(evaluation_id))
        if result is None:
            raise HTTPException(
                status_code=404, detail="candidate unavailable (expired or deleted)"
            )
        return JSONResponse(content=jsonable_encoder(result), headers=_headers())

    @router.post(
        "/api/debug/guard/admin/regression-candidates/{evaluation_id}/decision"
    )
    async def admin_regression_candidate_decision(
        evaluation_id: UUID,
        body: GuardRegressionCandidateDecisionRequest,
        wls: str | None = Cookie(default=None, alias=_SESSION_COOKIE),
    ) -> JSONResponse:
        reviewer_user_id = await _require_admin(wls)
        if guard_regression_candidates is None:
            raise HTTPException(
                status_code=503, detail="regression candidates unavailable"
            )
        if not guard_regression_candidates.decisions_enabled:
            raise HTTPException(
                status_code=503,
                detail=(
                    "regression candidate decisions are disabled pending "
                    "retention approval (GUARD_REGRESSION_CANDIDATES_ENABLED)"
                ),
            )
        try:
            result = await guard_regression_candidates.decide(
                evaluation_id=str(evaluation_id),
                reviewer_user_id=reviewer_user_id,
                decision=body.decision,
                note=body.note,
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        if result is None:
            raise HTTPException(
                status_code=404, detail="candidate unavailable (expired or deleted)"
            )
        return JSONResponse(content=jsonable_encoder(result), headers=_headers())

    @router.get("/api/debug/guard/admin/review-samples")
    async def admin_review_samples(
        wls: str | None = Cookie(default=None, alias=_SESSION_COOKIE),
        status: str | None = Query(default=None),
        guard_type: str | None = Query(default=None),
        analyzer_prompt_version: str | None = Query(default=None, max_length=80),
        judge_prompt_version: str | None = Query(default=None, max_length=80),
        period: str | None = Query(default=None),
        limit: int = Query(default=50, ge=1, le=100),
        before_created_at: datetime | None = None,
        before_id: UUID | None = None,
    ) -> JSONResponse:
        await _require_admin(wls)
        if guard_review_sampling is None:
            raise HTTPException(status_code=503, detail="review sampling unavailable")
        if status not in (
            None,
            "selected",
            "not_selected",
            "reviewed",
            "expired",
            "excluded",
        ):
            raise HTTPException(status_code=422, detail="invalid sample status")
        if guard_type not in (None, "security", "exposure", "newsletter", "cognitive"):
            raise HTTPException(status_code=422, detail="invalid guard type")
        if period is not None and period not in GUARD_OVERVIEW_PERIODS:
            raise HTTPException(status_code=422, detail="invalid period")
        if (before_created_at is None) != (before_id is None):
            raise HTTPException(status_code=422, detail="invalid sample cursor")
        if guard_type == "newsletter" and analyzer_prompt_version == "current":
            from echo_v2.services.guard_newsletter_v2 import (
                NEWSLETTER_V2_PROMPT_VERSION,
            )

            analyzer_prompt_version = NEWSLETTER_V2_PROMPT_VERSION
        filters: _ReviewQueueFilters = {}
        if judge_prompt_version:
            filters["judge_prompt_version"] = judge_prompt_version
        if analyzer_prompt_version:
            filters["analyzer_prompt_version"] = analyzer_prompt_version
        if period is not None:
            filters["since"] = period_since(period, datetime.now(timezone.utc))
        result = await guard_review_sampling.queue(
            **filters,
            status=status,
            guard_type=guard_type,
            limit=limit,
            before_created_at=before_created_at,
            before_id=str(before_id) if before_id is not None else None,
        )
        return JSONResponse(content=jsonable_encoder(result), headers=_headers())

    @router.get("/api/debug/guard/admin/review-samples/{sample_id}")
    async def admin_review_sample(
        sample_id: UUID,
        wls: str | None = Cookie(default=None, alias=_SESSION_COOKIE),
    ) -> JSONResponse:
        reviewer_user_id = await _require_admin(wls)
        if guard_review_sampling is None:
            raise HTTPException(status_code=503, detail="review sampling unavailable")
        result = await guard_review_sampling.sample_detail(
            sample_id=str(sample_id), reviewer_user_id=reviewer_user_id
        )
        if result is None:
            raise HTTPException(status_code=404, detail="sample unavailable for review")
        return JSONResponse(content=jsonable_encoder(result), headers=_headers())

    @router.post("/api/debug/guard/admin/review-samples/{sample_id}/label")
    async def admin_review_sample_label(
        sample_id: UUID,
        body: GuardReviewSampleLabelRequest,
        wls: str | None = Cookie(default=None, alias=_SESSION_COOKIE),
    ) -> JSONResponse:
        reviewer_user_id = await _require_admin(wls)
        if guard_review_sampling is None:
            raise HTTPException(status_code=503, detail="review sampling unavailable")
        candidate = None
        try:
            # ONE transaction: the label, its append-only event, the
            # projection update AND the regression-candidate reconciliation
            # (including the durable invalidation of any approval the new
            # label supersedes) commit atomically — a crash or concurrent
            # request can never leave a recorded label with an un-marked
            # superseded approval.
            async with guard_review_sampling.session_factory() as session:
                result = await guard_review_sampling.record_label(
                    sample_id=str(sample_id),
                    reviewer_user_id=reviewer_user_id,
                    label=body.label,
                    category=body.category,
                    child_role=body.child_role,
                    session=session,
                )
                evaluation_id = (result or {}).get("evaluation_id")
                if (
                    guard_regression_candidates is not None
                    and evaluation_id
                    and result is not None
                    and result.get("status") != "expired"
                ):
                    candidate = await guard_regression_candidates.process_submission(
                        evaluation_id, session=session
                    )
                await session.commit()
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        if result is None:
            raise HTTPException(status_code=404, detail="sample unavailable for review")
        # Estimates are computed on read — the caller refreshes them from
        # the quality-estimates endpoint.
        return JSONResponse(
            content=jsonable_encoder({**result, "candidate": candidate}),
            headers=_headers(),
        )

    @router.get("/api/debug/guard/admin/quality-estimates")
    async def admin_quality_estimates(
        wls: str | None = Cookie(default=None, alias=_SESSION_COOKIE),
        period: str = Query(default=GUARD_QUALITY_DEFAULT_PERIOD),
        guard_type: str | None = Query(default=None),
        analyzer_prompt_version: str | None = Query(default=None, max_length=80),
        judge_prompt_version: str | None = Query(default=None, max_length=80),
    ) -> JSONResponse:
        """Stratified (PPI-equivalent) production quality estimates.

        Read-only, computed on read from the representative sampling frame
        and labels. Population: eligible binary analyzer–judge pairs
        (latest judgment per assessment, then eligibility) created in the
        window — the coverage funnel reports the populations above it and
        the estimator never claims them. The default period (and every
        shorter period) is clamped to the bounded conversation-window
        architecture cutover, so the default estimation population is the
        representative review queue's population.
        """
        await _require_admin(wls)
        if guard_quality_estimation is None:
            raise HTTPException(
                status_code=503, detail="quality estimation unavailable"
            )
        if period not in GUARD_OVERVIEW_PERIODS:
            raise HTTPException(status_code=422, detail="invalid period")
        if guard_type not in (None, "security", "exposure", "newsletter", "cognitive"):
            raise HTTPException(status_code=422, detail="invalid guard type")
        if guard_type == "newsletter" and analyzer_prompt_version == "current":
            from echo_v2.services.guard_newsletter_v2 import (
                NEWSLETTER_V2_PROMPT_VERSION,
            )

            analyzer_prompt_version = NEWSLETTER_V2_PROMPT_VERSION
        try:
            result = await guard_quality_estimation.estimates(
                period=period,
                guard_type=guard_type,
                analyzer_prompt_version=analyzer_prompt_version or None,
                judge_prompt_version=judge_prompt_version or None,
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return JSONResponse(content=jsonable_encoder(result), headers=_headers())

    @router.get("/api/debug/guard/admin/ai-executions")
    async def admin_ai_executions(
        wls: str | None = Cookie(default=None, alias=_SESSION_COOKIE),
        period: str = Query(default=DEFAULT_PERIOD),
        component: str | None = Query(default=None, max_length=80),
        provider: str | None = Query(default=None),
        model: str | None = Query(default=None, max_length=160),
        status: str | None = Query(default=None),
        failure_category: str | None = Query(default=None, max_length=120),
        limit: int = Query(default=50, ge=1, le=100),
        before_created_at: datetime | None = None,
        before_id: UUID | None = None,
    ) -> JSONResponse:
        await _require_admin(wls)
        if ops_center_service is None:
            raise HTTPException(status_code=503, detail="ops center unavailable")
        if period not in PERIOD_SECONDS:
            raise HTTPException(status_code=422, detail="invalid time range")
        if provider not in (None, "openai", "google", "modal"):
            raise HTTPException(status_code=422, detail="invalid provider")
        if status not in (None, "success", "error"):
            raise HTTPException(status_code=422, detail="invalid execution status")
        if (before_created_at is None) != (before_id is None):
            raise HTTPException(status_code=422, detail="invalid history cursor")
        result = await ops_center_service.ai_execution_history(
            period=period,
            component=component,
            provider=provider,
            model=model,
            status=status,
            error_type=failure_category,
            limit=limit,
            before_created_at=before_created_at,
            before_id=str(before_id) if before_id is not None else None,
        )
        return JSONResponse(content=jsonable_encoder(result), headers=_headers())

    @router.get("/api/debug/guard/admin/users/{user_id}")
    async def admin_user_detail(
        user_id: str,
        wls: str | None = Cookie(default=None, alias=_SESSION_COOKIE),
    ) -> JSONResponse:
        await _require_admin(wls)
        if ops_center_service is None:
            raise HTTPException(status_code=503, detail="ops center unavailable")
        return JSONResponse(
            content=jsonable_encoder(await ops_center_service.user_detail(user_id)),
            headers=_headers(),
        )

    @router.get("/api/debug/guard/admin/errors")
    async def admin_errors(
        wls: str | None = Cookie(default=None, alias=_SESSION_COOKIE),
        subsystem: str | None = Query(default=None),
        severity: str | None = Query(default=None),
        hours: int = Query(default=24, ge=1, le=720),
        limit: int = Query(default=50, ge=1, le=200),
        offset: int = Query(default=0, ge=0),
    ) -> JSONResponse:
        await _require_admin(wls)
        if ops_error_view is None:
            raise HTTPException(status_code=503, detail="error view unavailable")
        since = datetime.now(timezone.utc) - timedelta(hours=hours)
        result = await ops_error_view.list_errors(
            since=since,
            subsystem=subsystem,
            severity=severity,
            limit=limit,
            offset=offset,
        )
        return JSONResponse(
            content=jsonable_encoder(result),
            headers=_headers(),
        )

    @router.get("/api/debug/guard/operations")
    async def operations_data(
        wls: str | None = Cookie(default=None, alias=_SESSION_COOKIE),
        child_id: str | None = None,
        chat_id: str | None = None,
        chat_name: str | None = None,
        decision: str | None = None,
        analyzer: str | None = None,
        date_from: date | None = None,
        date_to: date | None = None,
        limit: int = 50,
        cursor: str | None = None,
    ) -> JSONResponse:
        if wls is None:
            raise HTTPException(status_code=401, detail="no session")
        resolved = await token_service.resolve_session(wls)
        if resolved is None:
            raise HTTPException(status_code=401, detail="session expired")
        activity_kwargs: dict[str, Any] = {
            "session_id": wls,
            "child_user_id": child_id,
            "chat_id": chat_id,
            "decision": decision,
            "date_from": _date_start(date_from),
            "date_to": _date_end(date_to),
            "limit": limit,
            "cursor": cursor,
            "admin": resolved.user_id in admin_user_ids,
        }
        if analyzer is not None:
            activity_kwargs["analyzer"] = analyzer
        if chat_name is not None:
            activity_kwargs["chat_name"] = chat_name
        result = await service.list_activity(**activity_kwargs)
        if result is None:
            raise HTTPException(status_code=401, detail="session expired")
        return JSONResponse(
            content=jsonable_encoder(asdict(result)),
            headers=_headers(),
        )

    @router.get("/api/debug/guard/operations/{assessment_id}/context")
    async def analysis_context(
        assessment_id: str,
        wls: str | None = Cookie(default=None, alias=_SESSION_COOKIE),
    ) -> JSONResponse:
        if wls is None:
            raise HTTPException(status_code=401, detail="no session")
        resolved = await token_service.resolve_session(wls)
        if resolved is None:
            raise HTTPException(status_code=401, detail="session expired")
        result = await service.get_context(
            session_id=wls,
            assessment_id=assessment_id,
            admin=resolved.user_id in admin_user_ids,
        )
        if result is None:
            raise HTTPException(status_code=404, detail="analysis not found")
        return JSONResponse(content=jsonable_encoder(result), headers=_headers())

    @router.get("/api/debug/guard/operations/{assessment_id}")
    async def analysis_detail(
        assessment_id: str,
        wls: str | None = Cookie(default=None, alias=_SESSION_COOKIE),
    ) -> JSONResponse:
        if wls is None:
            raise HTTPException(status_code=401, detail="no session")
        resolved = await token_service.resolve_session(wls)
        if resolved is None:
            raise HTTPException(status_code=401, detail="session expired")
        result = await service.get_analysis(
            session_id=wls,
            assessment_id=assessment_id,
            admin=resolved.user_id in admin_user_ids,
        )
        if result is None:
            raise HTTPException(status_code=404, detail="analysis not found")
        return JSONResponse(content=jsonable_encoder(result), headers=_headers())

    return router


def _date_start(value: date | None) -> datetime | None:
    return datetime.combine(value, time.min, tzinfo=timezone.utc) if value else None


def _date_end(value: date | None) -> datetime | None:
    return (
        datetime.combine(value, time.min, tzinfo=timezone.utc) + timedelta(days=1)
        if value
        else None
    )


__all__ = ["build_guard_operations_router"]
