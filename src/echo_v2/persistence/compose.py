"""Composition helpers for the Postgres persistence layer.

Builds standalone repositories and a :class:`PostgresUnitOfWork` factory
from :class:`DBSettings`, for use by the future app bootstrap. Not wired
into FastAPI in this milestone — the module-level ``green_webhook_router``
singleton stays in-memory so tests without Docker keep working.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from echo_v2.app.webhooks.inbox import PostgresWebhookInbox
from echo_v2.persistence.alerted_incident_repository import (
    PostgresAlertedIncidentRepository,
)
from echo_v2.persistence.baileys_events import BaileysEventRepository
from echo_v2.persistence.credential_cipher import (
    CredentialCipher,
    IdentityCredentialCipher,
    LocalKeyCredentialCipher,
)
from echo_v2.persistence.db import (
    async_session_factory,
    create_async_engine_from_settings,
)
from echo_v2.persistence.green_instance_pool import (
    PostgresGreenInstancePoolRepository,
)
from echo_v2.persistence.guard_eval import PostgresGuardEvalRepository
from echo_v2.persistence.guard_judge_evaluations import (
    PostgresGuardJudgeEvaluationRepository,
)
from echo_v2.persistence.guard_operations import (
    PostgresGuardAnalysisTelemetryRepository,
)
from echo_v2.persistence.media_enrichment import PostgresMessageEnrichmentRepository
from echo_v2.persistence.postgres_ai_usage_events import (
    PostgresAiUsageEventRepository,
)
from echo_v2.persistence.postgres_chat import (
    PostgresAnalysisCommitRepository,
    PostgresChatStateRepository,
    PostgresIngestionRepository,
    PostgresMessageRepository,
    PostgresWaitingForMeActiveRepository,
    PostgresWaitingForMeResultRepository,
)
from echo_v2.persistence.postgres_digest import PostgresDailyDigestRepository
from echo_v2.persistence.postgres_feedback import (
    PostgresChatMuteRepository,
    PostgresChatNotInterestedClickRepository,
    PostgresWaitingForMeActionRepository,
    PostgresWaitingForMeFeedbackRepository,
)
from echo_v2.persistence.postgres_guard import (
    PostgresGuardAnalysisCommitRepository,
    PostgresGuardAnalysisRepository,
    PostgresGuardChatStateRepository,
    PostgresGuardianChildLinkRepository,
    PostgresGuardianConsentRepository,
)
from echo_v2.persistence.postgres_guard_alert import PostgresGuardAlertRepository
from echo_v2.persistence.postgres_guard_daily_stats import (
    PostgresGuardDailyStatsRepository,
)
from echo_v2.persistence.postgres_guard_exposure import (
    PostgresGuardExposureAssessmentRepository,
)
from echo_v2.persistence.postgres_guard_exposure_delivery import (
    PostgresExposureDeliveryRepository,
)
from echo_v2.persistence.postgres_guard_feedback import PostgresGuardFeedbackRepository
from echo_v2.persistence.postgres_guard_parent_feedback import (
    PostgresGuardParentFeedbackRepository,
)
from echo_v2.persistence.postgres_guard_parent_feedback_review import (
    PostgresGuardParentFeedbackReviewJobRepository,
)
from echo_v2.persistence.postgres_guard_simple import (
    PostgresGuardSimpleAssessmentRepository,
)
from echo_v2.persistence.postgres_idempotency import PostgresIdempotencyStore
from echo_v2.persistence.postgres_ops_digests import PostgresOpsDigestRepository
from echo_v2.persistence.postgres_parent_attention_delivery import (
    PostgresParentAttentionDeliveryOutcomeRepository,
    PostgresParentAttentionDeliveryRepository,
)
from echo_v2.persistence.postgres_pipeline_events import PostgresPipelineEventRepository
from echo_v2.persistence.postgres_scheduled_actions import (
    PostgresScheduledActionRepository,
)
from echo_v2.persistence.postgres_state_webhook import (
    PostgresStateWebhookRepository,
)
from echo_v2.persistence.postgres_waha_event_inbox import (
    PostgresWahaEventInboxRepository,
)
from echo_v2.persistence.postgres_waha_sessions import PostgresWahaSessionRepository
from echo_v2.persistence.postgres_waha_workers import PostgresWahaWorkerRegistry
from echo_v2.persistence.postgres_webhook_dedup import PostgresWebhookDedupStore
from echo_v2.persistence.postgres_whatsapp_connections import (
    PostgresWhatsAppConnectionRepository,
)
from echo_v2.persistence.settings import DBSettings
from echo_v2.persistence.unit_of_work import PostgresUnitOfWork
from echo_v2.persistence.waiting_list_tokens import (
    PostgresWaitingListSessionRepository,
)
from echo_v2.persistence.waitlist import PostgresWaitlistRepository

__all__ = ["PostgresRepos", "build_postgres_repos"]


@dataclass
class PostgresRepos:
    """Standalone Postgres repositories + a UoW factory."""

    connections: PostgresWhatsAppConnectionRepository
    baileys_events: BaileysEventRepository
    green_instance_pool: PostgresGreenInstancePoolRepository
    webhooks: PostgresWebhookDedupStore
    state_webhooks: PostgresStateWebhookRepository
    bot_inbox: PostgresWebhookInbox
    idempotency: PostgresIdempotencyStore[Any]
    scheduled_actions: PostgresScheduledActionRepository
    messages: PostgresMessageRepository
    message_enrichments: PostgresMessageEnrichmentRepository
    pipeline_events: PostgresPipelineEventRepository
    chat_state: PostgresChatStateRepository
    ingestion: PostgresIngestionRepository
    wfm_results: PostgresWaitingForMeResultRepository
    wfm_active: PostgresWaitingForMeActiveRepository
    analysis_commit: PostgresAnalysisCommitRepository
    guardian_child_links: PostgresGuardianChildLinkRepository
    guardian_consents: PostgresGuardianConsentRepository
    guard_chat_state: PostgresGuardChatStateRepository
    guard_analysis_results: PostgresGuardAnalysisRepository
    guard_analysis_commit: PostgresGuardAnalysisCommitRepository
    guard_analysis_telemetry: PostgresGuardAnalysisTelemetryRepository
    guard_simple_assessments: PostgresGuardSimpleAssessmentRepository
    guard_exposure_assessments: PostgresGuardExposureAssessmentRepository
    guard_exposure_delivery: PostgresExposureDeliveryRepository
    parent_attention_delivery: PostgresParentAttentionDeliveryRepository
    parent_attention_delivery_outcomes: PostgresParentAttentionDeliveryOutcomeRepository
    guard_alerts: PostgresGuardAlertRepository
    guard_feedback: PostgresGuardFeedbackRepository
    guard_parent_feedback: PostgresGuardParentFeedbackRepository
    guard_parent_feedback_reviews: PostgresGuardParentFeedbackReviewJobRepository
    guard_eval: PostgresGuardEvalRepository
    guard_judge_evaluations: PostgresGuardJudgeEvaluationRepository
    alerted_incidents: PostgresAlertedIncidentRepository
    wfm_feedback: PostgresWaitingForMeFeedbackRepository
    wfm_actions: PostgresWaitingForMeActionRepository
    chat_mutes: PostgresChatMuteRepository
    chat_not_interested_clicks: PostgresChatNotInterestedClickRepository
    daily_digests: PostgresDailyDigestRepository
    waiting_list_sessions: PostgresWaitingListSessionRepository
    waitlist: PostgresWaitlistRepository
    ai_usage_events: PostgresAiUsageEventRepository
    ops_digests: PostgresOpsDigestRepository
    guard_daily_stats: PostgresGuardDailyStatsRepository
    waha_event_inbox: PostgresWahaEventInboxRepository
    waha_workers: PostgresWahaWorkerRegistry
    waha_sessions: PostgresWahaSessionRepository
    session_factory: async_sessionmaker[AsyncSession]
    unit_of_work: Callable[[], PostgresUnitOfWork]


def build_postgres_repos(settings: DBSettings) -> PostgresRepos:
    """Build standalone Postgres repos + UoW factory from settings.

    The cipher is :class:`LocalKeyCredentialCipher` if ``settings.credential_key``
    is set, else :class:`IdentityCredentialCipher` (test/dev only — production
    must set ``ECHO_CREDENTIAL_KEY``).
    """
    engine = create_async_engine_from_settings(settings)
    factory = async_session_factory(engine)

    cipher: CredentialCipher
    if settings.credential_key is not None:
        cipher = LocalKeyCredentialCipher(settings.credential_key)
    else:
        cipher = IdentityCredentialCipher()

    connections = PostgresWhatsAppConnectionRepository(factory, cipher)
    baileys_events = BaileysEventRepository(factory)
    green_instance_pool = PostgresGreenInstancePoolRepository(factory, cipher)
    webhooks = PostgresWebhookDedupStore(factory)
    state_webhooks = PostgresStateWebhookRepository(factory)
    bot_inbox = PostgresWebhookInbox(factory)
    idempotency: PostgresIdempotencyStore[Any] = PostgresIdempotencyStore(factory)
    scheduled_actions = PostgresScheduledActionRepository(factory)
    messages = PostgresMessageRepository(factory)
    message_enrichments = PostgresMessageEnrichmentRepository(factory)
    pipeline_events = PostgresPipelineEventRepository(factory)
    chat_state = PostgresChatStateRepository(factory)
    ingestion = PostgresIngestionRepository(factory)
    wfm_results = PostgresWaitingForMeResultRepository(factory)
    wfm_active = PostgresWaitingForMeActiveRepository(factory)
    analysis_commit = PostgresAnalysisCommitRepository(factory)
    guardian_child_links = PostgresGuardianChildLinkRepository(factory)
    guardian_consents = PostgresGuardianConsentRepository(factory)
    guard_chat_state = PostgresGuardChatStateRepository(factory)
    guard_analysis_results = PostgresGuardAnalysisRepository(factory)
    guard_analysis_commit = PostgresGuardAnalysisCommitRepository(factory)
    guard_analysis_telemetry = PostgresGuardAnalysisTelemetryRepository(factory)
    guard_simple_assessments = PostgresGuardSimpleAssessmentRepository(factory)
    guard_exposure_assessments = PostgresGuardExposureAssessmentRepository(factory)
    guard_exposure_delivery = PostgresExposureDeliveryRepository(factory)
    parent_attention_delivery = PostgresParentAttentionDeliveryRepository(factory)
    parent_attention_delivery_outcomes = (
        PostgresParentAttentionDeliveryOutcomeRepository(factory)
    )
    guard_alerts = PostgresGuardAlertRepository(factory)
    guard_feedback = PostgresGuardFeedbackRepository(factory)
    guard_parent_feedback = PostgresGuardParentFeedbackRepository(factory)
    guard_parent_feedback_reviews = PostgresGuardParentFeedbackReviewJobRepository(
        factory
    )
    guard_eval = PostgresGuardEvalRepository(factory)
    guard_judge_evaluations = PostgresGuardJudgeEvaluationRepository(factory)
    alerted_incidents = PostgresAlertedIncidentRepository(factory)
    wfm_feedback = PostgresWaitingForMeFeedbackRepository(factory)
    wfm_actions = PostgresWaitingForMeActionRepository(factory)
    chat_mutes = PostgresChatMuteRepository(factory)
    chat_not_interested_clicks = PostgresChatNotInterestedClickRepository(factory)
    daily_digests = PostgresDailyDigestRepository(factory)
    waiting_list_sessions = PostgresWaitingListSessionRepository(factory)
    waitlist = PostgresWaitlistRepository(factory)
    ai_usage_events = PostgresAiUsageEventRepository(factory)
    ops_digests = PostgresOpsDigestRepository(factory)
    guard_daily_stats = PostgresGuardDailyStatsRepository(factory)
    waha_event_inbox = PostgresWahaEventInboxRepository(factory)
    waha_workers = PostgresWahaWorkerRegistry(factory)

    # A UoW factory bound to the same session_factory + cipher.
    class _BoundUoW(PostgresUnitOfWork):
        def __init__(self) -> None:
            super().__init__(factory, cipher)

    return PostgresRepos(
        connections=connections,
        baileys_events=baileys_events,
        green_instance_pool=green_instance_pool,
        webhooks=webhooks,
        state_webhooks=state_webhooks,
        bot_inbox=bot_inbox,
        idempotency=idempotency,
        scheduled_actions=scheduled_actions,
        messages=messages,
        message_enrichments=message_enrichments,
        pipeline_events=pipeline_events,
        chat_state=chat_state,
        ingestion=ingestion,
        wfm_results=wfm_results,
        wfm_active=wfm_active,
        analysis_commit=analysis_commit,
        guardian_child_links=guardian_child_links,
        guardian_consents=guardian_consents,
        guard_chat_state=guard_chat_state,
        guard_analysis_results=guard_analysis_results,
        guard_analysis_commit=guard_analysis_commit,
        guard_analysis_telemetry=guard_analysis_telemetry,
        guard_simple_assessments=guard_simple_assessments,
        guard_exposure_assessments=guard_exposure_assessments,
        guard_exposure_delivery=guard_exposure_delivery,
        parent_attention_delivery=parent_attention_delivery,
        parent_attention_delivery_outcomes=parent_attention_delivery_outcomes,
        guard_alerts=guard_alerts,
        guard_feedback=guard_feedback,
        guard_parent_feedback=guard_parent_feedback,
        guard_parent_feedback_reviews=guard_parent_feedback_reviews,
        guard_eval=guard_eval,
        guard_judge_evaluations=guard_judge_evaluations,
        alerted_incidents=alerted_incidents,
        wfm_feedback=wfm_feedback,
        wfm_actions=wfm_actions,
        chat_mutes=chat_mutes,
        chat_not_interested_clicks=chat_not_interested_clicks,
        daily_digests=daily_digests,
        waiting_list_sessions=waiting_list_sessions,
        waitlist=waitlist,
        ai_usage_events=ai_usage_events,
        ops_digests=ops_digests,
        guard_daily_stats=guard_daily_stats,
        waha_event_inbox=waha_event_inbox,
        waha_workers=waha_workers,
        waha_sessions=PostgresWahaSessionRepository(factory),
        session_factory=factory,
        unit_of_work=_BoundUoW,
    )
