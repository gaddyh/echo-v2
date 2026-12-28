"""Echo v2 application bootstrap.

Wires the full dependency graph and creates the FastAPI app:

* Postgres persistence layer (connections, idempotency, scheduled actions).
* Green API messaging (sends scheduled messages from the user's WhatsApp).
* 360dialog bot channel (Echo Business Bot — receives commands, sends
  confirmations).
* SchedulingFlowService (3-step state machine: vCard → message → time).
* SchedulingService + Scheduler (executes due actions idempotently).
* Webhook routes: Green (user's WhatsApp events) + 360dialog (bot).

Env vars (all required in production):
    DATABASE_URL              — postgresql+psycopg://...
    ECHO_CREDENTIAL_KEY       — Fernet key for credential encryption
    ECHO_DEFAULT_PHONE_REGION — ISO 3166-1 alpha-2 (default: IL)
    GREEN_API_PARTNER_TOKEN   — Green partner API token
    GREEN_API_PARTNER_URL     — Green API base (default: https://api.green-api.com)
    D360_API_KEY              — 360dialog bot phone-number API key
    D360_WEBHOOK_SECRET       — bearer secret for 360dialog webhook auth
    OPENAI_API_KEY            — for LLM time parser fallback
"""

from __future__ import annotations

import asyncio
import logging
import math
import os
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any, Literal

from dotenv import load_dotenv
from fastapi import FastAPI

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from openai import AsyncOpenAI
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from echo_v2.app.webhooks.dialog360 import build_router as build_dialog360_router
from echo_v2.app.webhooks.green import (
    ChatEventDispatcher,
)
from echo_v2.app.webhooks.green import (
    build_router as build_green_router,
)
from echo_v2.integrations.baileys.client import BaileysClient, BaileysMediaUrlResolver
from echo_v2.integrations.baileys.messaging import BaileysMessaging
from echo_v2.integrations.baileys.provisioner import BaileysProvisioner
from echo_v2.integrations.baileys.settings import load_settings as load_baileys_settings
from echo_v2.integrations.dialog360.client import Dialog360Client
from echo_v2.integrations.dialog360.events import Dialog360EventAdapter
from echo_v2.integrations.dialog360.settings import Dialog360Settings
from echo_v2.integrations.green.client import GreenClient
from echo_v2.integrations.green.messaging import GreenMessaging
from echo_v2.integrations.green.settings import load_settings as load_green_settings
from echo_v2.observability import LoggingEventSink
from echo_v2.persistence.compose import build_postgres_repos
from echo_v2.persistence.conversation_state import InMemoryConversationStateRepository
from echo_v2.persistence.settings import load_db_settings
from echo_v2.persistence.user_resolver import PostgresUserResolver
from echo_v2.ports.whatsapp import WhatsAppMessaging, WhatsAppProvisioner
from echo_v2.services.baileys_connection_state_consumer import (
    BaileysConnectionStateConsumer,
)
from echo_v2.services.baileys_message_consumer import BaileysMessageConsumer
from echo_v2.services.chat_analysis_worker import (
    ChatAnalysisProcessor,
    ChatAnalysisWorker,
)
from echo_v2.services.chat_ingestion import ChatIngestionService
from echo_v2.services.guard_judges_service import (
    GuardJudgeRuntimeConfig,
    GuardJudgesService,
)
from echo_v2.services.scheduler import Scheduler
from echo_v2.services.scheduling import SchedulingService
from echo_v2.services.scheduling_flow import SchedulingFlowService
from echo_v2.services.time_parser import CombinedTimeParser, LLMTimeParser

__all__ = ["create_app"]

_logger = logging.getLogger("echo_v2.app")
logging.basicConfig(level=logging.INFO)


def _guard_judge_flag(name: str) -> bool:
    return os.environ.get(name, "false").lower() in ("1", "true", "yes")


def _guard_judge_rate(name: str, default: float) -> float:
    try:
        value = float(os.environ.get(name, str(default)))
    except ValueError:
        _logger.error("invalid %s; evaluation sampling disabled", name)
        return 0.0
    if not math.isfinite(value) or not 0.0 <= value <= 1.0:
        _logger.error("invalid %s; evaluation sampling disabled", name)
        return 0.0
    return value


def _guard_judge_daily_limit() -> float:
    try:
        value = float(os.environ.get("GUARD_JUDGE_DAILY_COST_LIMIT_USD", "10.0"))
    except ValueError:
        _logger.error(
            "invalid GUARD_JUDGE_DAILY_COST_LIMIT_USD; judge calls will be skipped"
        )
        return 0.0
    if not math.isfinite(value) or value < 0:
        _logger.error(
            "invalid GUARD_JUDGE_DAILY_COST_LIMIT_USD; judge calls will be skipped"
        )
        return 0.0
    return value


def _guard_judge_int(name: str, default: int, *, maximum: int) -> int:
    try:
        value = int(os.environ.get(name, str(default)))
    except ValueError:
        _logger.error("invalid %s; using safe default %s", name, default)
        return default
    if not 0 <= value <= maximum:
        _logger.error("invalid %s; using safe default %s", name, default)
        return default
    return value


def _guard_judge_timeout() -> float:
    try:
        value = float(os.environ.get("GUARD_JUDGE_TIMEOUT_SECONDS", "60"))
    except ValueError:
        _logger.error("invalid GUARD_JUDGE_TIMEOUT_SECONDS; using 60")
        return 60.0
    if not math.isfinite(value) or not 1 <= value <= 300:
        _logger.error("invalid GUARD_JUDGE_TIMEOUT_SECONDS; using 60")
        return 60.0
    return value


GUARD_ANALYSIS_MODES = ("legacy", "universal", "cognitive_shadow", "cognitive")


def _parse_guard_analysis_mode(
    value: str | None,
) -> tuple[str, bool, bool, bool]:
    """Validate ``GUARD_ANALYSIS_MODE`` — never a silent default.

    Returns ``(mode, universal_mode, cognitive_shadow, cognitive)``.
    ``legacy`` (the default) keeps the existing Security+Exposure analyzers;
    ``universal`` routes non-newsletter chats to the frozen Universal
    Analyzer; ``cognitive_shadow`` additionally evaluates the pinned
    guardmyteen_ai CognitiveAnalyzer without generating additional
    notifications (the Universal analyzer stays authoritative);
    ``cognitive`` makes the cognitive analyzer authoritative. Switching
    back is an environment change only — no code deployment.
    """
    mode = (value or "legacy").strip().lower()
    if mode not in GUARD_ANALYSIS_MODES:
        raise RuntimeError(
            f"Invalid GUARD_ANALYSIS_MODE={mode!r}: expected "
            + " or ".join(repr(m) for m in GUARD_ANALYSIS_MODES)
        )
    return (
        mode,
        mode != "legacy",
        mode == "cognitive_shadow",
        mode == "cognitive",
    )


def _parse_guard_identity_mode(value: str | None) -> str:
    """Validate ``GUARD_IDENTITY_MODE`` — never a silent default.

    Returns the mode string. ``legacy`` (the default) preserves the
    existing participant-label derivations byte-identically;
    ``stable_pseudonymized`` treats the incoming persisted identities as
    authoritative and passes them through the pipeline verbatim (no
    alias generation, no P-renumbering, no disambiguation suffixes) —
    Phase 1 of the pseudonymization architecture, preparing for the
    upstream pseudonymization that lands in Phase 2. Not activated in
    production until Phase 2 is complete; switching back is an
    environment change only.
    """
    from echo_v2.services.guard_conversation import GUARD_IDENTITY_MODES

    mode = (value or "legacy").strip().lower()
    if mode not in GUARD_IDENTITY_MODES:
        raise RuntimeError(
            f"Invalid GUARD_IDENTITY_MODE={mode!r}: expected "
            + " or ".join(repr(m) for m in GUARD_IDENTITY_MODES)
        )
    return mode


def _build_openai_client() -> tuple[Any, AsyncOpenAI]:
    """Build a single shared OpenAI client, optionally LangSmith-wrapped.

    When ``LANGSMITH_TRACING=true``, the client is wrapped with
    ``langsmith.wrappers.wrap_openai`` so every chat completion becomes
    a child span under the current trace.

    Returns ``(client, raw_client)`` where ``raw_client`` is the
    underlying ``AsyncOpenAI`` that must be closed on shutdown. When
    tracing is disabled, ``client is raw_client``.

    When ``OPENAI_API_KEY`` is empty, a dummy key is used so the client
    constructs without error — actual API calls will fail, but the app
    can still boot (e.g. for tests or when LLM features are disabled).
    """
    from openai import AsyncOpenAI

    api_key = os.environ.get("OPENAI_API_KEY", "") or "dummy-key-for-boot"
    raw_client = AsyncOpenAI(api_key=api_key)

    tracing_enabled = os.environ.get("LANGSMITH_TRACING", "false").lower() in (
        "1",
        "true",
        "yes",
    )
    if tracing_enabled:
        # While developing observability, show all inputs/outputs in LangSmith.
        # The @traceable sanitizers still hash IDs on the service-level traces.
        # TODO: re-enable hiding once we're confident in what's visible.
        os.environ.setdefault("LANGSMITH_HIDE_INPUTS", "false")
        os.environ.setdefault("LANGSMITH_HIDE_OUTPUTS", "false")

        from langsmith.wrappers import wrap_openai

        traced_client = wrap_openai(raw_client)
        _logger.info("OpenAI client wrapped with LangSmith tracing")
        return traced_client, raw_client

    return raw_client, raw_client


class _SessionUserResolver:
    """Adapts :class:`PostgresUserResolver` to the :class:`UserResolver` protocol.

    Creates a fresh session per ``resolve`` call from the shared session
    factory, so the resolver is safe to use across requests without holding
    a long-lived session.
    """

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    async def resolve(self, phone: str) -> tuple[str, str] | None:
        async with self._session_factory() as session:
            resolver = PostgresUserResolver(session)
            return await resolver.resolve(phone)


def _ops_center_settings_from_env(waha_settings: Any) -> Any:
    """Ops Center thresholds from the environment (testable wiring)."""
    from echo_v2.services.ops_center_service import OpsCenterSettings

    return OpsCenterSettings(
        waha_heartbeat_timeout_seconds=waha_settings.heartbeat_timeout_seconds,
        waha_message_max_attempts=int(
            os.environ.get("WAHA_MESSAGE_MAX_ATTEMPTS", "10")
        ),
        waha_message_lease_seconds=int(
            os.environ.get("WAHA_MESSAGE_LEASE_SECONDS", "60")
        ),
        waha_command_max_attempts=int(waha_settings.command_max_attempts),
        waha_command_lease_seconds=int(waha_settings.command_lease_seconds),
        baileys_message_max_attempts=int(
            os.environ.get("BAILEYS_MESSAGE_MAX_ATTEMPTS", "10")
        ),
        baileys_lease_seconds=int(
            os.environ.get("BAILEYS_MESSAGE_LEASE_SECONDS", "60")
        ),
        inbox_backlog_warning_seconds=float(
            os.environ.get("WAHA_BACKLOG_ALERT_SECONDS", "3600")
        ),
        analysis_overdue_seconds=float(
            os.environ.get("OPS_HEALTH_ANALYSIS_OVERDUE_SECONDS", "600")
        ),
        analyzer_failure_threshold=int(
            os.environ.get("OPS_HEALTH_ANALYZER_FAILURES_THRESHOLD", "5")
        ),
        analysis_backlog_threshold=int(
            os.environ.get("OPS_HEALTH_ANALYSIS_BACKLOG_THRESHOLD", "20")
        ),
        notification_overdue_seconds=float(
            os.environ.get("OPS_HEALTH_NOTIFICATION_OVERDUE_SECONDS", "900")
        ),
        media_url_expiry_seconds=float(
            os.environ.get("OPS_HEALTH_MEDIA_URL_EXPIRY_SECONDS", "86400")
        ),
        expired_lease_grace_seconds=float(
            os.environ.get("OPS_HEALTH_EXPIRED_LEASE_GRACE_SECONDS", "300")
        ),
        connection_activity_freshness_seconds=float(
            os.environ.get("CONNECTION_ACTIVITY_FRESHNESS_SECONDS", "86400")
        ),
        verification_exempt_user_ids=frozenset(
            user_id.strip()
            for user_id in os.environ.get(
                "GUARD_VERIFICATION_EXEMPT_USER_IDS", ""
            ).split(",")
            if user_id.strip()
        ),
    )


def create_app() -> FastAPI:
    """Build the fully wired FastAPI application."""
    load_dotenv()

    # --- persistence -------------------------------------------------------
    db_settings = load_db_settings()
    repos = build_postgres_repos(db_settings)

    # --- OpenAI client (shared, optionally LangSmith-wrapped) -------------
    from echo_v2.observability.privacy import ensure_hash_key_or_fail

    ensure_hash_key_or_fail()
    openai_client, raw_openai_client = _build_openai_client()

    # --- AI usage recorder (cost ledger) -----------------------------------
    from echo_v2.services.reporting.ai_usage_recorder import AiUsageRecorder
    from echo_v2.services.reporting.pricing_service import PricingService

    pricing_service = PricingService()
    ai_usage_recorder = AiUsageRecorder(
        repo=repos.ai_usage_events,
        pricing=pricing_service,
    )
    _logger.info("ai usage recorder built")

    # --- provider clients (user's WhatsApp — sends scheduled messages) -----
    from echo_v2.integrations.green.provisioner import GreenProvisioner

    # Provider selection is needed by both onboarding and scheduled sends.
    whatsapp_provider = os.environ.get("WHATSAPP_PROVIDER", "green").lower()
    green_client: GreenClient | None = None
    baileys_client: BaileysClient | None = None
    messaging: WhatsAppMessaging
    provisioner: WhatsAppProvisioner
    green_provisioner: GreenProvisioner | None = None
    if whatsapp_provider == "baileys":
        baileys_client = BaileysClient(load_baileys_settings())
        messaging = BaileysMessaging(baileys_client)
        provisioner = BaileysProvisioner(baileys_client)
    elif whatsapp_provider == "green":
        green_settings = load_green_settings()
        green_client = GreenClient(settings=green_settings)
        messaging = GreenMessaging(
            client=green_client,
            credential_resolver=repos.connections,
        )
        green_provisioner = GreenProvisioner(
            client=green_client,
            credential_resolver=repos.connections,
        )
        provisioner = green_provisioner
    else:
        raise ValueError(f"unsupported WHATSAPP_PROVIDER: {whatsapp_provider}")

    # --- WAHA session management (Phase 3, agent-based) --------------------
    # Echo is the control plane: it allocates sessions and enqueues management
    # commands that the per-VM agent executes against its local WAHA
    # (127.0.0.1:3000). Echo never connects to a worker and holds no WAHA
    # credentials. WAHA is receive-only: no WhatsApp message sending. The
    # router keeps the default provider for everything except new WAHA
    # onboardings (flag-gated) and existing WAHA connections (routed by
    # provider, so they stay manageable even when the flag is off).
    from echo_v2.integrations.waha.provisioner import WahaProvisioner
    from echo_v2.integrations.waha.settings import load_waha_settings
    from echo_v2.services.provisioner_router import ProvisionerRouter
    from echo_v2.services.waha_chat_metadata_sync import WahaChatMetadataSyncService
    from echo_v2.services.waha_session_service import WahaSessionService

    # The participant identity mode is parsed once, early: the WAHA
    # chat-metadata display-name sync and the stable ingestion pipeline
    # below both branch on it (see _parse_guard_identity_mode for the
    # mode semantics and the stability warning).
    guard_identity_mode = _parse_guard_identity_mode(
        os.environ.get("GUARD_IDENTITY_MODE")
    )
    stable_identity_mode = guard_identity_mode == "stable_pseudonymized"

    waha_settings = load_waha_settings()
    from echo_v2.persistence.postgres_waha_upgrade_monitor import (
        PostgresWahaUpgradeMonitor,
    )

    upgrade_monitor = (
        PostgresWahaUpgradeMonitor(
            repos.session_factory,
            interval_seconds=waha_settings.upgrade_monitor_interval_seconds,
            heartbeat_timeout_seconds=waha_settings.heartbeat_timeout_seconds,
            github_token=os.environ.get("WAHA_UPGRADE_MONITOR_GITHUB_TOKEN", ""),
        )
        if waha_settings.upgrade_monitor_enabled
        else None
    )
    waha_provisioner = WahaProvisioner(
        sessions=repos.waha_sessions,
        settings=waha_settings,
    )
    waha_session_service = WahaSessionService(
        sessions=repos.waha_sessions,
        settings=waha_settings,
        chat_state_repo=repos.chat_state,
        guard_chat_state_repo=repos.guard_chat_state,
    )
    onboarding_provisioner: WhatsAppProvisioner = ProvisionerRouter(
        default=provisioner,
        waha=waha_provisioner,
        waha_onboarding_enabled=waha_settings.onboarding_enabled,
    )
    if waha_settings.onboarding_enabled:
        _logger.info(
            "waha onboarding enabled (command_lease_seconds=%s, "
            "command_max_attempts=%d)",
            waha_settings.command_lease_seconds,
            waha_settings.command_max_attempts,
        )

    # --- WAHA chat metadata sync (groups + newsletters, display names) ---
    # One sweep loop enqueues get_chat_metadata commands for connected
    # sessions due a refresh (or with unnamed group/channel chats); the
    # agent fetches the names from its local WAHA and the result is
    # applied by the session service. Flag-gated: default off, zero
    # behavior change when disabled (no commands are ever enqueued).
    # In stable-pseudonymized mode the sync keeps running (the Phase 2D
    # newsletter exemption): newsletter chats keep their ORIGINAL
    # channel ids, so their display names sync exactly like legacy —
    # while group chat names can never apply (the stable ingestion
    # persists pseudonymized group ids that raw group ids never match),
    # so no third-party group display name is ever stored.
    waha_chat_metadata_sync: WahaChatMetadataSyncService | None = None
    if waha_settings.chat_metadata_enabled:
        waha_chat_metadata_sync = WahaChatMetadataSyncService(
            sessions=repos.waha_sessions,
            chat_state_repo=repos.chat_state,
            guard_chat_state_repo=repos.guard_chat_state,
            poll_interval_seconds=waha_settings.chat_metadata_poll_seconds,
            refresh_seconds=waha_settings.chat_metadata_refresh_seconds,
        )
        _logger.info(
            "waha chat metadata sync enabled (poll_seconds=%s, refresh_seconds=%s)",
            waha_settings.chat_metadata_poll_seconds,
            waha_settings.chat_metadata_refresh_seconds,
        )

    # --- 360dialog (Echo Business Bot — conversational interface) ---------
    d360_settings = Dialog360Settings()
    d360_client = Dialog360Client(settings=d360_settings)

    # --- onboarding service (OTP-based WhatsApp onboarding) ---------------
    from echo_v2.persistence.user_repository import PostgresUserRepository
    from echo_v2.services.green_instance_pool import GreenInstancePool
    from echo_v2.services.onboarding import OnboardingService

    user_repo = PostgresUserRepository(repos.session_factory)
    webhook_base_url = os.environ.get(
        "ECHO_WEBHOOK_BASE_URL",
        "https://i-me.onrender.com",
    )

    # --- green instance pool (pre-created instances for fast onboarding) ---
    # Pool size 0 disables the pool entirely (pool=None → onboarding creates
    # instances on demand, the current behavior). The pool is also disabled
    # while WAHA onboarding is enabled — pool hits would bypass the WAHA
    # router and provision Green connections.
    pool_size = int(os.environ.get("GREEN_INSTANCE_POOL_SIZE", "1"))
    pool: GreenInstancePool | None = None
    if (
        whatsapp_provider == "green"
        and pool_size > 0
        and not waha_settings.onboarding_enabled
    ):
        assert green_provisioner is not None
        assert green_client is not None
        pool = GreenInstancePool(
            provisioner=green_provisioner,
            green_client=green_client,
            repo=repos.green_instance_pool,
            connection_repo=repos.connections,
            webhook_base_url=webhook_base_url,
            target_size=pool_size,
        )
        _logger.info("green instance pool enabled (target_size=%d)", pool_size)
    else:
        _logger.info("green instance pool disabled (GREEN_INSTANCE_POOL_SIZE=0)")

    onboarding_service = OnboardingService(
        bot=d360_client,
        user_repo=user_repo,
        connection_repo=repos.connections,
        provisioner=onboarding_provisioner,
        green_client=green_client,
        webhook_base_url=webhook_base_url,
        pool=pool,
        guardian_child_links=repos.guardian_child_links,
        guardian_consents=repos.guardian_consents,
        reconnect_requests=repos.baileys_events,
        pipeline_events=repos.pipeline_events,
        waha_reconciler=waha_session_service,
        disconnect_template_name=os.environ.get(
            "DISCONNECT_TEMPLATE_NAME", "guard_reconnect_v1"
        ),
    )
    # Late-bind: onboarding implements the lifecycle side-effect hooks
    # (QR delivery, connection-established, disconnect notification).
    waha_session_service.bind_onboarding_hooks(onboarding_service)

    # --- scheduling service (executes due actions) ------------------------
    # Persistent idempotency store — survives restarts, prevents double-sends.
    # The Postgres implementation is built in compose.py as repos.idempotency.
    idempotency_store = repos.idempotency
    # --- snooze reminder validator --------------------------------------
    # Before sending a snooze reminder, check that the active item still
    # matches the state when the reminder was scheduled. This prevents
    # stale reminders from firing after the item was done, dismissed,
    # re-snoozed, or received a new message (version change).
    from echo_v2.services.feedback_service import make_snooze_reminder_validator

    snooze_validator = make_snooze_reminder_validator(repos.wfm_active)

    scheduling_service = SchedulingService(
        action_repo=repos.scheduled_actions,
        connection_repo=repos.connections,
        messaging=messaging,
        idempotency_store=idempotency_store,
        event_sink=LoggingEventSink(),
        bot_channel=d360_client,
        send_validator=snooze_validator,
        baileys_event_repo=repos.baileys_events,
    )

    # --- time parser (regex first, LLM fallback) --------------------------
    llm_parser = LLMTimeParser(
        client=openai_client,
        model=os.environ.get("LLM_MODEL_NAME", "gpt-4.1"),
        recorder=ai_usage_recorder,
    )
    time_parser = CombinedTimeParser(llm_parser=llm_parser)

    # --- scheduling flow service (3-step bot conversation) ----------------
    from echo_v2.persistence.contacts import PostgresContactRepository

    contact_repo = PostgresContactRepository(repos.session_factory)
    flow_service = SchedulingFlowService(
        bot=d360_client,
        state_repo=InMemoryConversationStateRepository(),
        scheduling_service=scheduling_service,
        time_parser=time_parser,
        user_resolver=_SessionUserResolver(repos.session_factory),
        contact_repo=contact_repo,
    )

    # --- scheduler (background poller) -------------------------------------
    scheduler = Scheduler(
        service=scheduling_service,
        action_repo=repos.scheduled_actions,
        lease_seconds=float(os.environ.get("SCHEDULER_LEASE_SECONDS", "300")),
        poll_interval_seconds=float(os.environ.get("SCHEDULER_POLL_INTERVAL", "5")),
    )

    baileys_event_consumer: BaileysConnectionStateConsumer | None = None
    if os.environ.get("BAILEYS_EVENT_CONSUMER_ENABLED", "false").lower() in (
        "1",
        "true",
        "yes",
    ):
        baileys_event_consumer = BaileysConnectionStateConsumer(
            repos.baileys_events,
            poll_interval_seconds=float(
                os.environ.get("BAILEYS_EVENT_POLL_INTERVAL_MS", "1000")
            )
            / 1000,
            batch_size=int(os.environ.get("BAILEYS_EVENT_BATCH_SIZE", "50")),
            lease_seconds=int(os.environ.get("BAILEYS_EVENT_LEASE_SECONDS", "60")),
            max_attempts=int(os.environ.get("BAILEYS_EVENT_MAX_ATTEMPTS", "10")),
            onboarding_service=onboarding_service,
        )

    # --- chat ingestion (saves messages + manages analysis queue) ----------
    # Build the Echo bot's own chat_id once, early, so ingestion, the
    # analysis worker, and the debug view all exclude it consistently.
    # Uses the existing phone→chat_id normalizer so a config like
    # "+972..." doesn't break the match.
    from echo_v2.services.scheduling_flow import _phone_to_chat_id

    bot_phone = os.environ.get("ECHO_BOT_PHONE", "972559937256")
    bot_chat_id = _phone_to_chat_id(bot_phone)
    excluded_chat_ids = frozenset({bot_chat_id})
    _logger.info("Echo bot chat excluded from analysis: %s", bot_chat_id)

    guard_shadow_enabled = os.environ.get("GUARD_SHADOW_ENABLED", "false").lower() in (
        "1",
        "true",
        "yes",
    )
    guard_alerts_enabled = os.environ.get("GUARD_ALERTS_ENABLED", "true").lower() in (
        "1",
        "true",
        "yes",
    )
    guard_simple_enabled = os.environ.get("GUARD_SIMPLE_ENABLED", "false").lower() in (
        "1",
        "true",
        "yes",
    )

    # --- Guard analysis mode (Universal Analyzer arm) ------------------------
    # See _parse_guard_analysis_mode for the mode semantics. Cognitive modes
    # are NOT activated in production until explicit cutover approval —
    # switching the environment variable back rolls back without a code
    # deployment. Invalid values fail startup loudly — never a silent default.
    (
        guard_analysis_mode,
        guard_universal_mode,
        guard_cognitive_shadow_mode,
        guard_cognitive_mode,
    ) = _parse_guard_analysis_mode(os.environ.get("GUARD_ANALYSIS_MODE"))
    if guard_analysis_mode != "legacy" and not guard_simple_enabled:
        raise RuntimeError(
            f"GUARD_ANALYSIS_MODE={guard_analysis_mode} requires "
            "GUARD_SIMPLE_ENABLED=true"
        )

    # --- Guard participant identity mode (pseudonymization Phase 1) ----------
    # Parsed once above (the WAHA metadata sync and the stable pipeline
    # branch on it). The default ``legacy`` keeps every participant-label
    # derivation byte-identical; ``stable_pseudonymized`` passes incoming
    # identities through verbatim AND activates the Phase 2C stable WAHA
    # ingestion pipeline below (pseudonymization before the first durable
    # write). Invalid values fail startup loudly — never a silent default.
    # The stable mode is NOT activated in production until the Phase 2D
    # verification and the Phase 2E cutover approval.
    if guard_identity_mode != "legacy":
        _logger.warning(
            "GUARD_IDENTITY_MODE=%s active: incoming participant identities are "
            "passed through verbatim (no alias generation, no P-renumbering), "
            "and BOTH ingestion providers (WAHA batch and Baileys message "
            "consumer) pseudonymize before the first durable write "
            "(Phase 2C). Do not enable it in production before the Phase 2D "
            "verification and the Phase 2E cutover approval.",
            guard_identity_mode,
        )

    # --- WAHA stable-pseudonymized ingestion (pseudonymization Phase 2C) ----
    # Fail-closed configuration: the complete stable pipeline (Phase 2A
    # registry + Phase 2B service + sanitized inbox + failure records)
    # either constructs or startup refuses — never a silent legacy
    # fallback for a mode that promised pseudonymization. Legacy mode
    # constructs nothing: zero AI calls, zero behavior change.
    stable_waha_ingestion: Any | None = None
    derived_text_pseudonymizer: Any | None = None
    pseudonymization_http_client: Any | None = None
    if stable_identity_mode:
        from echo_v2.persistence.postgres_guard_identity import (
            PostgresGuardParticipantIdentityRepository,
        )
        from echo_v2.persistence.postgres_waha_ingestion_failures import (
            PostgresWahaIngestionFailureRepository,
        )
        from echo_v2.persistence.user_repository import PostgresUserRepository
        from echo_v2.services.guard_identity_registry import (
            GuardParticipantIdentityRegistry,
            parse_guard_identity_hmac_secret,
        )
        from echo_v2.services.guard_pseudonymization import (
            build_guard_pseudonymization_service,
            load_guard_pseudonymization_settings,
        )
        from echo_v2.services.waha_stable_ingestion import (
            DerivedTextPseudonymizer,
            WahaStableIngestionService,
            load_waha_stable_ingestion_settings,
        )

        pseudonymization_settings = load_guard_pseudonymization_settings()
        if pseudonymization_settings is None:
            raise RuntimeError(
                "GUARD_IDENTITY_MODE=stable_pseudonymized requires "
                "GUARD_PSEUDONYMIZATION_MODEL to be configured — refusing to "
                "start the stable ingestion pipeline without its "
                "pseudonymization stage (fail closed, never a silent "
                "legacy fallback)"
            )
        if not os.environ.get("OPENAI_API_KEY"):
            raise RuntimeError(
                "GUARD_IDENTITY_MODE=stable_pseudonymized requires OPENAI_API_KEY "
                "for the pseudonymization provider — refusing to start (fail "
                "closed)"
            )
        # Validates (≥32 bytes) and fails closed on a missing/weak secret —
        # never a silently forked identity namespace.
        identity_hmac_secret = parse_guard_identity_hmac_secret(
            os.environ.get("GUARD_IDENTITY_HMAC_SECRET")
        )
        stable_ingestion_settings = load_waha_stable_ingestion_settings()
        # A PLAIN httpx client: the raw-name detection stage is never
        # wrapped with a tracing client (no LangSmith) and never routed to
        # an unapproved provider; closed in the lifespan shutdown.
        import httpx

        pseudonymization_http_client = httpx.AsyncClient(
            timeout=pseudonymization_settings.timeout_seconds
        )
        pseudonymization_service = build_guard_pseudonymization_service(
            pseudonymization_http_client,
            pseudonymization_settings,
            api_key=os.environ.get("OPENAI_API_KEY", ""),
            hmac_secret=identity_hmac_secret,
        )
        participant_identity_registry = GuardParticipantIdentityRegistry(
            PostgresGuardParticipantIdentityRepository(repos.session_factory),
            hmac_secret=identity_hmac_secret,
        )
        stable_users = PostgresUserRepository(repos.session_factory)
        stable_waha_ingestion = WahaStableIngestionService(
            session_factory=repos.session_factory,
            inbox=repos.waha_event_inbox,
            failures=PostgresWahaIngestionFailureRepository(repos.session_factory),
            connections=repos.connections,
            messages=repos.messages,
            users=stable_users,
            identity_registry=participant_identity_registry,
            pseudonymization=pseudonymization_service,
            hmac_secret=identity_hmac_secret,
            excluded_chat_ids=excluded_chat_ids,
            settings=stable_ingestion_settings,
            ai_usage=ai_usage_recorder,
        )
        derived_text_pseudonymizer = DerivedTextPseudonymizer(
            identity_registry=participant_identity_registry,
            messages=repos.messages,
            users=stable_users,
            pseudonymization=pseudonymization_service,
            hmac_secret=identity_hmac_secret,
            settings=stable_ingestion_settings,
            ai_usage=ai_usage_recorder,
        )
        _logger.warning(
            "WAHA stable-pseudonymized ingestion (Phase 2C) ACTIVE: raw "
            "envelopes are never persisted, third-party identities become "
            "stable P/E labels, and media-derived text passes the "
            "pseudonymization boundary (model=%s)",
            pseudonymization_settings.model,
        )

    # --- Newsletter Guard (third analyzer, one-way channels) ----------------
    # Master feature flag: default OFF, zero behavior change when disabled.
    # Enabling routes @newsletter chats exclusively to the Newsletter
    # analyzer on a 60-minute scheduling interval. Newsletter alerts are
    # delivered by the Incident Tracker only (there is no legacy delivery
    # path for them), so a misconfigured deployment must fail loudly at
    # startup rather than silently process assessments without delivering
    # required alerts.
    guard_newsletter_analyzer_enabled = os.environ.get(
        "GUARD_NEWSLETTER_ANALYZER_ENABLED", "false"
    ).lower() in ("1", "true", "yes")
    if guard_newsletter_analyzer_enabled and not os.environ.get(
        "GUARD_INCIDENT_TRACKER_ENABLED", "false"
    ).lower() in ("1", "true", "yes"):
        raise RuntimeError(
            "GUARD_NEWSLETTER_ANALYZER_ENABLED=true requires "
            "GUARD_INCIDENT_TRACKER_ENABLED=true: newsletter alerts are "
            "delivered exclusively by the Incident Tracker, and a "
            "misconfigured deployment must not process newsletter "
            "assessments without delivering required alerts"
        )
    newsletter_quiet_period_seconds = float(
        os.environ.get("GUARD_NEWSLETTER_QUIET_PERIOD_SECONDS", "3600")
    )

    # --- Guard parent feedback (Phase 1) -----------------------------------
    # Feature-level fail-closed: invalid or missing retention configuration
    # disables feedback processing and feedback-template selection for this
    # process (with a prominent operational error) but never prevents Echo
    # from starting or interrupts Guard monitoring and alert delivery.
    guard_parent_feedback_requested = os.environ.get(
        "GUARD_PARENT_FEEDBACK_ENABLED", "false"
    ).lower() in ("1", "true", "yes")
    guard_feedback_template_requested = os.environ.get(
        "GUARD_FEEDBACK_TEMPLATE_ENABLED", "false"
    ).lower() in ("1", "true", "yes")
    guard_feedback_retention_days: int | None = None
    try:
        parsed_retention = int(
            os.environ.get("GUARD_PARENT_FEEDBACK_RETENTION_DAYS", "")
        )
        if parsed_retention > 0:
            guard_feedback_retention_days = parsed_retention
    except ValueError:
        guard_feedback_retention_days = None

    guard_parent_feedback_enabled = guard_parent_feedback_requested
    guard_feedback_template_enabled = guard_feedback_template_requested
    if guard_parent_feedback_requested and guard_feedback_retention_days is None:
        _logger.error(
            "GUARD_PARENT_FEEDBACK_ENABLED=true but "
            "GUARD_PARENT_FEEDBACK_RETENTION_DAYS is unset or invalid — "
            "disabling Guard parent feedback processing and feedback-template "
            "selection for this process; Guard monitoring and alert delivery "
            "continue with the existing templates. Provide a reviewed positive "
            "retention duration before enabling the feature."
        )
        guard_parent_feedback_enabled = False
        guard_feedback_template_enabled = False
    if not guard_parent_feedback_enabled and guard_feedback_template_enabled:
        _logger.warning(
            "GUARD_FEEDBACK_TEMPLATE_ENABLED=true without a functioning "
            "feedback handler — forcing the existing Guard templates so no "
            "feedback buttons are sent without callback handling."
        )
        guard_feedback_template_enabled = False
    guard_feedback_templates_effective = (
        guard_parent_feedback_enabled and guard_feedback_template_enabled
    )
    guard_feedback_security_template_name = os.environ.get(
        "GUARD_SECURITY_FEEDBACK_ALERT_TEMPLATE_NAME", "guard_security_alert_he_v2"
    )
    guard_feedback_exposure_template_name = os.environ.get(
        "GUARD_EXPOSURE_FEEDBACK_ALERT_TEMPLATE_NAME", "guard_exposure_alert_he_v2"
    )
    guard_feedback_newsletter_template_name = os.environ.get(
        "GUARD_NEWSLETTER_FEEDBACK_ALERT_TEMPLATE_NAME", "guard_newsletter_alert_he_v2"
    )
    # --- Guard parent feedback review loop (LangSmith annotation queue) ---
    # Disabled by default until the queue, privacy requirements and the
    # delivery path have been verified. Fail-closed: enabling review with
    # a missing queue ID, LangSmith API key, or observability hash key
    # (needed for opaque correlation IDs) disables the review loop for
    # this process with an operational error — feedback collection,
    # thank-you messages and Guard monitoring continue unaffected.
    guard_feedback_review_requested = os.environ.get(
        "GUARD_PARENT_FEEDBACK_REVIEW_ENABLED", "false"
    ).lower() in ("1", "true", "yes")
    guard_feedback_review_queue_id = os.environ.get(
        "GUARD_PARENT_FEEDBACK_ANNOTATION_QUEUE_ID", ""
    )
    guard_feedback_review_project = os.environ.get(
        "GUARD_PARENT_FEEDBACK_REVIEW_PROJECT", "echo-guard-parent-feedback-review"
    )
    guard_feedback_review_retention_days: int | None = None
    try:
        parsed_review_retention = int(
            os.environ.get("GUARD_PARENT_FEEDBACK_REVIEW_RETENTION_DAYS", "90")
        )
        if parsed_review_retention > 0:
            guard_feedback_review_retention_days = parsed_review_retention
    except ValueError:
        guard_feedback_review_retention_days = None
    guard_feedback_review_poll_seconds = float(
        os.environ.get("GUARD_PARENT_FEEDBACK_REVIEW_POLL_SECONDS", "30")
    )
    guard_feedback_review_enabled = (
        guard_feedback_review_requested
        and guard_parent_feedback_enabled
        and bool(guard_feedback_review_queue_id)
        and bool(os.environ.get("LANGSMITH_API_KEY"))
        and bool(os.environ.get("OBSERVABILITY_HASH_KEY"))
        and guard_feedback_review_retention_days is not None
    )
    if guard_feedback_review_requested and not guard_feedback_review_enabled:
        _logger.error(
            "GUARD_PARENT_FEEDBACK_REVIEW_ENABLED=true but the review loop is "
            "not fully configured (queue id, LANGSMITH_API_KEY, "
            "OBSERVABILITY_HASH_KEY, retention) or parent feedback is disabled "
            "— disabling the review loop for this process; feedback "
            "collection and Guard monitoring continue unaffected."
        )
    _logger.info(
        "guard parent feedback: handler=%s templates=%s retention_days=%s",
        guard_parent_feedback_enabled,
        guard_feedback_templates_effective,
        guard_feedback_retention_days,
    )
    ingestion_service = ChatIngestionService(
        repos.ingestion,
        quiet_period_seconds=float(os.environ.get("CHAT_QUIET_PERIOD_SECONDS", "300")),
        newsletter_routing_enabled=guard_newsletter_analyzer_enabled,
        newsletter_quiet_period_seconds=newsletter_quiet_period_seconds,
        private_only=os.environ.get("CHAT_PRIVATE_ONLY", "true").lower()
        in ("1", "true", "yes"),
        excluded_chat_ids=excluded_chat_ids,
        child_link_repo=repos.guardian_child_links,
        guard_chat_state_repo=repos.guard_chat_state,
        guard_shadow_enabled=guard_shadow_enabled,
        guard_simple_enabled=guard_simple_enabled,
        guard_simple_quiet_period_seconds=float(
            os.environ.get("GUARD_SIMPLE_QUIET_PERIOD_SECONDS", "300")
        ),
    )
    chat_dispatcher = ChatEventDispatcher(
        ingestion_service=ingestion_service,
        connection_repo=repos.connections,
        onboarding_service=onboarding_service,
    )

    baileys_message_consumer: BaileysMessageConsumer | None = None
    if os.environ.get("BAILEYS_MESSAGE_CONSUMER_ENABLED", "false").lower() in (
        "1",
        "true",
        "yes",
    ):
        # Stable-pseudonymized mode only (None in legacy — the consumer
        # keeps its byte-identical per-event loop): pseudonymization
        # before the first durable write, inside the existing consumer
        # path (see services/baileys_stable_ingestion.py).
        baileys_stable_ingestion: BaileysStableIngestionService | None = None
        if stable_identity_mode:
            from echo_v2.services.baileys_stable_ingestion import (
                BaileysStableIngestionService,
            )

            baileys_stable_ingestion = BaileysStableIngestionService(
                messages=repos.messages,
                ingestion=ingestion_service,
                users=stable_users,
                identity_registry=participant_identity_registry,
                pseudonymization=pseudonymization_service,
                hmac_secret=identity_hmac_secret,
                excluded_chat_ids=excluded_chat_ids,
                settings=stable_ingestion_settings,
                ai_usage=ai_usage_recorder,
            )
            _logger.warning(
                "Baileys stable-pseudonymized ingestion ACTIVE: claimed "
                "connector events are pseudonymized before their first "
                "durable write (P-label senders, opaque chat ids, "
                "identifier-redacted text; model=%s)",
                pseudonymization_settings.model
                if pseudonymization_settings is not None
                else "?",
            )
        baileys_message_consumer = BaileysMessageConsumer(
            repos.baileys_events,
            ingestion_service,
            poll_interval_seconds=float(
                os.environ.get("BAILEYS_MESSAGE_POLL_INTERVAL_MS", "1000")
            )
            / 1000,
            batch_size=int(os.environ.get("BAILEYS_MESSAGE_BATCH_SIZE", "50")),
            lease_seconds=int(os.environ.get("BAILEYS_MESSAGE_LEASE_SECONDS", "60")),
            max_attempts=int(os.environ.get("BAILEYS_MESSAGE_MAX_ATTEMPTS", "10")),
            stable_ingestion=baileys_stable_ingestion,
        )

    # --- WAHA message consumer (inbox rows → chat ingestion) ---------------
    from echo_v2.services.waha_media import (
        ChainedMediaUrlResolver,
        WahaMediaUrlResolver,
    )
    from echo_v2.services.waha_message_consumer import WahaMessageConsumer

    waha_message_consumer: WahaMessageConsumer | None = None
    waha_media_resolver: WahaMediaUrlResolver | None = None
    if os.environ.get("WAHA_MESSAGE_CONSUMER_ENABLED", "false").lower() in (
        "1",
        "true",
        "yes",
    ):
        waha_media_resolver = WahaMediaUrlResolver(
            repos.waha_event_inbox,
            max_bytes=int(
                os.environ.get("WAHA_MEDIA_MAX_BYTES", str(16 * 1024 * 1024))
            ),
        )
        waha_message_consumer = WahaMessageConsumer(
            repos.waha_event_inbox,
            repos.connections,
            ingestion_service,
            poll_interval_seconds=float(
                os.environ.get("WAHA_MESSAGE_POLL_INTERVAL_MS", "1000")
            )
            / 1000,
            batch_size=int(os.environ.get("WAHA_MESSAGE_BATCH_SIZE", "50")),
            lease_seconds=int(os.environ.get("WAHA_MESSAGE_LEASE_SECONDS", "60")),
            max_attempts=int(os.environ.get("WAHA_MESSAGE_MAX_ATTEMPTS", "10")),
            backlog_alert_seconds=float(
                os.environ.get("WAHA_BACKLOG_ALERT_SECONDS", "3600")
            ),
            pipeline_events=repos.pipeline_events,
        )
        _logger.info("WAHA message consumer enabled")

    # --- chat analysis worker (NOT started by default — CHAT_ANALYSIS_ENABLED)
    from echo_v2.persistence.guard_chat_lock import PostgresGuardChatLock
    from echo_v2.services.gemini_video_summarizer import GeminiVideoSummarizer
    from echo_v2.services.guard_analysis import GuardAnalysisProcessor
    from echo_v2.services.guard_analysis_worker import GuardAnalysisWorker
    from echo_v2.services.guard_analyzer import LLMGuardAnalyzer
    from echo_v2.services.guard_exposure_analyzer import (
        EXPOSURE_GUARD_ANALYZER_VERSION,
        EXPOSURE_GUARD_PROMPT_VERSION,
        ExposureAnalyzer,
    )
    from echo_v2.services.guard_newsletter_analyzer import (
        NEWSLETTER_GUARD_ANALYZER_VERSION,
        NEWSLETTER_GUARD_PROMPT_VERSION,
    )
    from echo_v2.services.guard_simple_analyzer import (
        SIMPLE_GUARD_ANALYZER_VERSION,
        SIMPLE_GUARD_PROMPT_VERSION,
        SimpleSafetyAnalyzer,
    )
    from echo_v2.services.guard_simple_processor import GuardSimpleProcessor
    from echo_v2.services.guard_simple_worker import GuardSimpleAnalysisWorker
    from echo_v2.services.guard_universal_analyzer import (
        UNIVERSAL_GUARD_ANALYZER_VERSION,
        UNIVERSAL_GUARD_PROMPT_VERSION,
    )
    from echo_v2.services.media_enrichment import MediaEnrichmentService
    from echo_v2.services.media_summarizer import OpenAIMediaSummarizer
    from echo_v2.services.summary_rewriter import SummaryRewriter
    from echo_v2.services.transcription_factory import build_transcriber
    from echo_v2.services.waiting_for_me_analyzer import (
        WFM_ANALYZER_VERSION,
        WFM_PROMPT_VERSION,
        LLMWaitingForMeAnalyzer,
    )

    transcriber = build_transcriber(recorder=ai_usage_recorder)
    _logger.info(
        "transcriber built: %s",
        type(transcriber).__name__ if transcriber else "None",
    )

    gemini_video_enabled = os.environ.get("GEMINI_VIDEO_ENABLED", "false").lower() in (
        "1",
        "true",
        "yes",
    )
    gemini_api_key = os.environ.get("GEMINI_API_KEY")
    video_link_enabled = os.environ.get(
        "VIDEO_LINK_ENRICHMENT_ENABLED", "false"
    ).lower() in ("1", "true", "yes")
    video_summarizer = None
    if gemini_video_enabled and gemini_api_key:
        video_summarizer = GeminiVideoSummarizer(
            api_key=gemini_api_key,
            model=os.environ.get("GEMINI_VIDEO_MODEL", "gemini-3.5-flash-lite"),
            max_bytes=int(
                os.environ.get("GEMINI_VIDEO_MAX_BYTES", str(15 * 1024 * 1024))
            ),
            youtube_max_seconds=int(
                os.environ.get("GEMINI_VIDEO_YOUTUBE_MAX_SECONDS", "60")
            ),
            recorder=ai_usage_recorder,
        )
        _logger.info("gemini video summarizer built: model=%s", video_summarizer._model)
    elif gemini_video_enabled:
        _logger.warning(
            "GEMINI_VIDEO_ENABLED is set but GEMINI_API_KEY is missing — videos will use placeholder"
        )

    media_summarizer = OpenAIMediaSummarizer(
        client=openai_client,
        video_summarizer=video_summarizer,
        recorder=ai_usage_recorder,
    )
    _logger.info("media summarizer built: %s", type(media_summarizer).__name__)
    media_resolvers: dict[str, object] = {}
    if baileys_client is not None:
        media_resolvers["baileys"] = BaileysMediaUrlResolver(baileys_client)
    if waha_media_resolver is not None:
        media_resolvers["waha"] = waha_media_resolver
    media_url_resolver = (
        ChainedMediaUrlResolver(media_resolvers) if media_resolvers else None
    )
    media_enrichment = MediaEnrichmentService(
        message_repo=repos.messages,
        enrichment_repo=repos.message_enrichments,
        transcriber=transcriber,
        media_summarizer=media_summarizer,
        media_url_resolver=media_url_resolver,
        enrichment_version=os.environ.get("MEDIA_ENRICHMENT_VERSION", "2026-10-17.1"),
        lease_seconds=int(os.environ.get("MEDIA_ENRICHMENT_LEASE_SECONDS", "300")),
        max_attempts=int(os.environ.get("MEDIA_ENRICHMENT_MAX_ATTEMPTS", "3")),
        retry_base_seconds=int(
            os.environ.get("MEDIA_ENRICHMENT_RETRY_BASE_SECONDS", "60")
        ),
        pipeline_events=repos.pipeline_events,
        video_enrichment_version=(
            os.environ.get("VIDEO_ENRICHMENT_VERSION", "2026-10-23.video.1")
            if gemini_video_enabled
            else None
        ),
        video_link_enabled=video_link_enabled,
        video_link_enrichment_version=(
            os.environ.get("VIDEO_LINK_ENRICHMENT_VERSION", "2026-10-24.video_link.1")
            if video_link_enabled
            else None
        ),
        # Stable-pseudonymized mode only (None in legacy — zero change):
        # the privacy boundary for media-derived text (transcripts,
        # summaries) before durable storage.
        derived_text_transform=derived_text_pseudonymizer,
    )

    ingestion_service.set_media_enrichment_service(media_enrichment)

    summary_rewriter = SummaryRewriter(
        client=openai_client,
        model=os.environ.get(
            "SUMMARY_REWRITER_MODEL",
            os.environ.get("LLM_MODEL_NAME", "gpt-4.1"),
        ),
        recorder=ai_usage_recorder,
    )
    _logger.info("summary rewriter built: %s", type(summary_rewriter).__name__)

    wfm_model = os.environ.get("LLM_MODEL_NAME", "gpt-4.1")
    analyzer = LLMWaitingForMeAnalyzer(
        client=openai_client,
        model=wfm_model,
        summary_rewriter=summary_rewriter,
        recorder=ai_usage_recorder,
    )
    analysis_processor = ChatAnalysisProcessor(
        message_repo=repos.messages,
        analyzer=analyzer,
        context_messages=5,
        max_no_outbound=20,
        transcriber=transcriber,
        media_summarizer=media_summarizer,
        media_url_resolver=media_url_resolver,
        enrichment_service=media_enrichment,
    )
    from echo_v2.services.analysis_judge import AnalysisJudge

    wfm_judge_enabled = os.environ.get("WFM_JUDGE_ENABLED", "false").lower() in (
        "1",
        "true",
        "yes",
    )
    judge = (
        AnalysisJudge(
            client=openai_client,
            model=os.environ.get("JUDGE_MODEL_NAME", "gpt-5.4"),
            recorder=ai_usage_recorder,
        )
        if wfm_judge_enabled
        else None
    )
    if judge is None:
        _logger.info("wfm judge disabled (WFM_JUDGE_ENABLED not truthy)")
    analysis_worker = ChatAnalysisWorker(
        chat_state_repo=repos.chat_state,
        processor=analysis_processor,
        commit_repo=repos.analysis_commit,
        poll_interval_seconds=float(
            os.environ.get("CHAT_ANALYSIS_POLL_INTERVAL", "60")
        ),
        judge=judge,
        excluded_chat_ids=excluded_chat_ids,
    )
    guard_model = os.environ.get(
        "GUARD_LLM_MODEL_NAME", os.environ.get("LLM_MODEL_NAME", "gpt-4.1")
    )
    guard_analyzer = LLMGuardAnalyzer(
        client=openai_client, model=guard_model, recorder=ai_usage_recorder
    )
    guard_processor = GuardAnalysisProcessor(
        message_repo=repos.messages,
        analyzer=guard_analyzer,
        analysis_repo=repos.guard_analysis_results,
        signal_window_hours=float(os.environ.get("GUARD_SIGNAL_WINDOW_HOURS", "24")),
        identity_mode=guard_identity_mode,
    )
    guard_worker = GuardAnalysisWorker(
        state_repo=repos.guard_chat_state,
        processor=guard_processor,
        commit_repo=repos.guard_analysis_commit,
        telemetry=repos.guard_analysis_telemetry,
        poll_interval_seconds=float(
            os.environ.get("GUARD_ANALYSIS_POLL_INTERVAL", "10")
        ),
        excluded_chat_ids=excluded_chat_ids,
    )

    class _ChildTimezoneResolver:
        async def get_timezone(self, child_user_id: str) -> str | None:
            return await user_repo.get_timezone_by_id(child_user_id)

    security_judge_enabled = _guard_judge_flag("GUARD_SECURITY_JUDGE_ENABLED")
    exposure_judge_enabled = _guard_judge_flag("GUARD_EXPOSURE_JUDGE_ENABLED")
    newsletter_judge_enabled = _guard_judge_flag("GUARD_NEWSLETTER_JUDGE_ENABLED")
    # The situation-level Cognitive Judge — default off; zero behavior
    # change when disabled (no trace collection, no judge jobs). Only
    # meaningful in authoritative cognitive mode: shadow mode keeps the
    # Universal judges and never enrolls cognitive situations.
    cognitive_judge_enabled = _guard_judge_flag("GUARD_COGNITIVE_JUDGE_ENABLED")
    guard_prompt_caching = _guard_judge_flag("GUARD_PROMPT_CACHING_ENABLED")
    security_judge: Any | None = None
    exposure_judge: Any | None = None
    newsletter_judge: Any | None = None
    cognitive_judge: Any | None = None
    google_judge_client: Any | None = None
    judge_provider = os.environ.get("GUARD_JUDGE_PROVIDER", "openai").lower()
    security_judge_model = (
        os.environ.get("GUARD_SECURITY_JUDGE_MODEL", "gpt-6-luna").strip()
        or "gpt-6-luna"
    )
    exposure_judge_model = (
        os.environ.get("GUARD_EXPOSURE_JUDGE_MODEL", "gpt-6-luna").strip()
        or "gpt-6-luna"
    )
    newsletter_judge_model = (
        os.environ.get("GUARD_NEWSLETTER_JUDGE_MODEL", "gpt-6-luna").strip()
        or "gpt-6-luna"
    )
    newsletter_reasoning_effort = os.environ.get(
        "GUARD_NEWSLETTER_JUDGE_REASONING_EFFORT", "medium"
    )
    cognitive_judge_model = (
        os.environ.get("GUARD_COGNITIVE_JUDGE_MODEL", "gpt-6-luna").strip()
        or "gpt-6-luna"
    )
    cognitive_judge_reasoning_effort = os.environ.get(
        "GUARD_COGNITIVE_JUDGE_REASONING_EFFORT", "medium"
    )
    cognitive_judge_sample_rate = _guard_judge_rate(
        "GUARD_COGNITIVE_JUDGE_SAMPLE_RATE", 1.0
    )
    security_reasoning_effort = os.environ.get(
        "GUARD_SECURITY_JUDGE_REASONING_EFFORT", "medium"
    )
    exposure_reasoning_effort = os.environ.get(
        "GUARD_EXPOSURE_JUDGE_REASONING_EFFORT", "medium"
    )
    judge_retries = _guard_judge_int("GUARD_JUDGE_MAX_RETRIES", 1, maximum=3)
    judge_timeout = _guard_judge_timeout()
    security_judge_sample_rate = _guard_judge_rate(
        "GUARD_SECURITY_JUDGE_SAMPLE_RATE", 1.0
    )
    exposure_judge_sample_rate = _guard_judge_rate(
        "GUARD_EXPOSURE_JUDGE_SAMPLE_RATE", 1.0
    )
    newsletter_judge_sample_rate = _guard_judge_rate(
        "GUARD_NEWSLETTER_JUDGE_SAMPLE_RATE", 1.0
    )
    judge_daily_cost_limit = _guard_judge_daily_limit()
    configured_lease = _guard_judge_int(
        "GUARD_JUDGE_JOB_LEASE_SECONDS", 300, maximum=3600
    )
    judge_lease_seconds = max(
        configured_lease,
        int(judge_timeout * (judge_retries + 1) * 2 + 30),
    )
    judge_retention_days = max(
        1, _guard_judge_int("GUARD_JUDGE_RETENTION_DAYS", 30, maximum=3650)
    )
    guard_review_sampling_enabled = os.environ.get(
        "GUARD_REVIEW_SAMPLING_ENABLED", "false"
    ).strip().lower() in ("1", "true", "yes", "on")
    guard_review_sampling_ff_rate = _guard_judge_rate(
        "GUARD_REVIEW_SAMPLING_FF_RATE", 0.05
    )
    glide_active_enabled = os.environ.get(
        "GUARD_GLIDE_ACTIVE_ENABLED", "true"
    ).strip().lower() in ("1", "true", "yes", "on")
    cognitive_review_sampling_enabled = os.environ.get(
        "GUARD_REVIEW_SAMPLING_COGNITIVE_ENABLED", "false"
    ).strip().lower() in ("1", "true", "yes", "on")
    cognitive_review_sampling_rate = _guard_judge_rate(
        "GUARD_REVIEW_SAMPLING_COGNITIVE_NO_ALERT_RATE", 0.05
    )
    if cognitive_review_sampling_rate == 0.0:
        _logger.error(
            "Invalid Cognitive no-alert sampling rate; Cognitive review disabled"
        )
        cognitive_review_sampling_enabled = False
        cognitive_review_sampling_rate = 0.05
    if judge_lease_seconds != configured_lease:
        _logger.warning(
            "Guard judge lease increased to %d seconds to cover timeout/retries",
            judge_lease_seconds,
        )
    if (
        security_judge_enabled
        or exposure_judge_enabled
        or newsletter_judge_enabled
        or cognitive_judge_enabled
    ):
        from echo_v2.services.guard_judge import GuardJudge

        judge_client: Any | None = (
            openai_client
            if judge_provider == "openai" and os.environ.get("OPENAI_API_KEY")
            else None
        )
        if judge_provider == "google":
            judge_api_key = os.environ.get("GUARD_JUDGE_API_KEY") or os.environ.get(
                "GEMINI_API_KEY", ""
            )
            if judge_api_key:
                try:
                    from google import genai

                    google_judge_client = genai.Client(api_key=judge_api_key)
                    judge_client = google_judge_client
                except Exception:
                    _logger.exception("failed to initialize Google Guard judge client")
        if judge_client is None:
            _logger.error(
                "Guard judge enabled but provider credentials are unavailable; "
                "judging remains disabled"
            )
        else:

            def _make_guard_judge(
                *, guard_type: Literal["security", "exposure", "newsletter"]
            ) -> Any | None:
                if guard_type == "security":
                    judge_model = security_judge_model
                    judge_effort = security_reasoning_effort
                elif guard_type == "newsletter":
                    judge_model = newsletter_judge_model
                    judge_effort = newsletter_reasoning_effort
                else:
                    judge_model = exposure_judge_model
                    judge_effort = exposure_reasoning_effort
                try:
                    return GuardJudge(
                        guard_type=guard_type,
                        client=judge_client,
                        provider=judge_provider,
                        model=judge_model,
                        reasoning_effort=judge_effort,
                        recorder=ai_usage_recorder,
                        max_retries=judge_retries,
                        timeout_seconds=judge_timeout,
                        prompt_caching=guard_prompt_caching,
                    )
                except ValueError:
                    _logger.exception(
                        "invalid %s Guard judge configuration", guard_type
                    )
                    return None

            if security_judge_enabled:
                security_judge = _make_guard_judge(guard_type="security")
            if exposure_judge_enabled:
                exposure_judge = _make_guard_judge(guard_type="exposure")
            if newsletter_judge_enabled:
                newsletter_judge = _make_guard_judge(guard_type="newsletter")
            # The Cognitive Judge shares the judge client/provider/config
            # surface (its own prompt and per-situation contract); only
            # constructed in authoritative cognitive mode — shadow mode
            # keeps the Universal judges unchanged.
            if cognitive_judge_enabled and guard_cognitive_mode:
                from echo_v2.services.guard_cognitive_judge import CognitiveJudge

                try:
                    cognitive_judge = CognitiveJudge(
                        client=judge_client,
                        provider=judge_provider,
                        model=cognitive_judge_model,
                        reasoning_effort=cognitive_judge_reasoning_effort,
                        recorder=ai_usage_recorder,
                        max_retries=judge_retries,
                        timeout_seconds=judge_timeout,
                        prompt_caching=guard_prompt_caching,
                    )
                except ValueError:
                    _logger.exception("invalid cognitive Guard judge configuration")
                    cognitive_judge = None

    security_model = os.environ.get("GUARD_SIMPLE_LLM_MODEL", guard_model)
    exposure_model = os.environ.get("GUARD_EXPOSURE_LLM_MODEL", guard_model)
    # gpt-6-luna is the pinned initial-release model (integration plan
    # amendment 6) — cheaper-model experiments are a separate follow-up.
    newsletter_model = os.environ.get("GUARD_NEWSLETTER_LLM_MODEL", "gpt-6-luna")
    universal_model = os.environ.get("GUARD_UNIVERSAL_LLM_MODEL", "gpt-6-luna")
    guard_prompt_caching = _guard_judge_flag("GUARD_PROMPT_CACHING_ENABLED")
    # Universal mode constructs ONLY the Universal processor — the legacy
    # Security/Exposure analyzers are not instantiated, so both analyzer
    # arms can never execute in the same process (mutual exclusion by
    # construction). Legacy mode keeps the wiring byte-identical. The
    # cognitive modes select the universal-arm analyzer implementation:
    # ``cognitive`` replaces it with the pinned guardmyteen_ai runtime
    # (its own httpx client, provider and analyzer instance, reused across
    # batches); ``cognitive_shadow`` keeps the Universal analyzer
    # authoritative and runs the cognitive runtime alongside for
    # evaluation only.
    simple_processor: Any | None = None
    universal_processor: Any | None = None
    cognitive_http_client: Any | None = None
    if guard_universal_mode:
        from echo_v2.services.guard_universal_analyzer import UniversalAnalyzer
        from echo_v2.services.guard_universal_processor import (
            GuardUniversalProcessor,
        )

        universal_analyzer: Any = UniversalAnalyzer(
            client=openai_client,
            model=universal_model,
            recorder=ai_usage_recorder,
        )
        analysis_mode = "universal"
        if guard_cognitive_mode or guard_cognitive_shadow_mode:
            import httpx
            from guardmyteen_ai.providers.openai import OpenAIProvider

            from echo_v2.services.guard_cognitive_analyzer import (
                GuardCognitiveAnalyzer,
            )

            cognitive_model = os.environ.get("GUARD_COGNITIVE_LLM_MODEL", "gpt-6-luna")
            cognitive_timeout_seconds = float(
                os.environ.get("GUARD_COGNITIVE_TIMEOUT_SECONDS", "300")
            )
            cognitive_max_calls = int(
                os.environ.get("GUARD_COGNITIVE_MAX_CALLS", "250")
            )
            cognitive_max_concurrency = int(
                os.environ.get("GUARD_COGNITIVE_MAX_CONCURRENCY", "8")
            )
            # One process-wide HTTP client + provider + analyzer, reused
            # across batches (the analyzer shares its concurrency semaphore
            # across all batches); closed in the lifespan shutdown. The
            # provider is instrumented inside the adapter — one billable
            # ledger row per actual model call, plus the non-billable
            # per-batch marker.
            cognitive_http_client = httpx.AsyncClient(timeout=cognitive_timeout_seconds)
            cognitive_analyzer = GuardCognitiveAnalyzer(
                OpenAIProvider(
                    cognitive_http_client,
                    api_key=os.environ.get("OPENAI_API_KEY", "")
                    or "dummy-key-for-boot",
                    model=cognitive_model,
                    prompt_caching=_guard_judge_flag(
                        "GUARD_COGNITIVE_PROMPT_CACHING_ENABLED"
                    ),
                    disable_automatic_cache=_guard_judge_flag(
                        "GUARD_COGNITIVE_DISABLE_AUTOMATIC_CACHE"
                    ),
                ),
                model=cognitive_model,
                timeout_seconds=cognitive_timeout_seconds,
                max_calls=cognitive_max_calls,
                max_concurrency=cognitive_max_concurrency,
                recorder=ai_usage_recorder,
                execution_mode=(
                    "shadow" if guard_cognitive_shadow_mode else "production"
                ),
                # Judge trace (sensitive situation content) is requested
                # only when the Cognitive Judge is active in authoritative
                # cognitive mode — it flows exclusively into judge job
                # snapshots, never diagnostics or telemetry.
                collect_judge_trace=(
                    cognitive_judge is not None and guard_cognitive_mode
                ),
                # Stable-pseudonymized opt-in ONLY: the alternative-identity
                # prompt explanation is active exclusively under
                # GUARD_IDENTITY_MODE=stable_pseudonymized; legacy keeps
                # the exact historical cognitive prompt.
                alternative_identities=stable_identity_mode,
            )
            if guard_cognitive_mode:
                universal_analyzer = cognitive_analyzer
                analysis_mode = "cognitive"
            else:
                from echo_v2.services.guard_cognitive_analyzer import (
                    ShadowCognitiveAnalyzer,
                )

                universal_analyzer = ShadowCognitiveAnalyzer(
                    primary=universal_analyzer,
                    cognitive=cognitive_analyzer,
                )
        universal_processor = GuardUniversalProcessor(
            message_repo=repos.messages,
            analyzer=universal_analyzer,
            timezone_resolver=_ChildTimezoneResolver(),
            enrichment_service=media_enrichment,
            max_messages=int(os.environ.get("GUARD_SIMPLE_MESSAGE_CAP", "50")),
            max_new_messages=int(os.environ.get("GUARD_MAX_NEW_MESSAGES", "40")),
            analysis_mode=analysis_mode,
            identity_mode=guard_identity_mode,
        )
    else:
        simple_processor = GuardSimpleProcessor(
            message_repo=repos.messages,
            analyzer=SimpleSafetyAnalyzer(
                client=openai_client,
                model=security_model,
                recorder=ai_usage_recorder,
                prompt_caching=guard_prompt_caching,
            ),
            exposure_analyzer=ExposureAnalyzer(
                client=openai_client,
                model=exposure_model,
                recorder=ai_usage_recorder,
                prompt_caching=guard_prompt_caching,
            ),
            assessment_repo=repos.guard_simple_assessments,
            timezone_resolver=_ChildTimezoneResolver(),
            enrichment_service=media_enrichment,
            max_messages=int(os.environ.get("GUARD_SIMPLE_MESSAGE_CAP", "50")),
            max_new_messages=int(os.environ.get("GUARD_MAX_NEW_MESSAGES", "40")),
            identity_mode=guard_identity_mode,
        )
    # Newsletter routing: constructed ONLY when the feature flag is on —
    # None keeps the worker byte-identical to the pre-newsletter behavior.
    # Shares the repository, checkpoint, outbox and worker machinery with
    # the Security arm; the 60-minute scheduling interval is armed at
    # ingestion (see ChatIngestionService).
    newsletter_processor: Any | None = None
    # Newsletter V2 (per-post decisions through the pinned GuardMyTeen
    # Newsletter V2 runtime): constructed ONLY when BOTH
    # GUARD_NEWSLETTER_ANALYZER_ENABLED and
    # GUARD_NEWSLETTER_ANALYZER_V2_ENABLED are on — V2 then REPLACES the
    # v1 newsletter arm for @newsletter chats. Flag off (default): the
    # v1 arm is constructed exactly as before (byte-identical).
    newsletter_v2_processor: Any | None = None
    newsletter_v2_http_client: Any | None = None
    guard_newsletter_v2_enabled = (
        os.environ.get("GUARD_NEWSLETTER_ANALYZER_V2_ENABLED", "false").lower()
        == "true"
    )
    if guard_newsletter_analyzer_enabled and guard_newsletter_v2_enabled:
        from datetime import timedelta as _timedelta

        import httpx as _httpx
        from guardmyteen_ai.newsletter_v2.runtime import NewsletterV2Engine
        from guardmyteen_ai.providers.openai import OpenAIProvider as _GmtProvider

        from echo_v2.persistence.postgres_newsletter_v2 import (
            PostgresNewsletterPostRepository,
            PostgresNewsletterSharedLinkCache,
        )
        from echo_v2.services.guard_newsletter_v2 import (
            DEFAULT_NEWSLETTER_V2_BATCH_SIZE,
            DEFAULT_NEWSLETTER_V2_MAX_ANALYZER_ATTEMPTS,
            GuardNewsletterV2Processor,
            RecordingNewsletterProvider,
        )
        from echo_v2.services.link_evidence import (
            DEFAULT_LINK_EVIDENCE_VERSION,
            LinkEvidenceProducer,
        )
        from echo_v2.services.safe_fetch import SafeFetcher

        newsletter_v2_model = os.environ.get(
            "GUARD_NEWSLETTER_V2_LLM_MODEL", "gpt-6-luna"
        )
        newsletter_v2_batch_size = int(
            os.environ.get(
                "GUARD_NEWSLETTER_V2_BATCH_SIZE",
                str(DEFAULT_NEWSLETTER_V2_BATCH_SIZE),
            )
        )
        newsletter_v2_vision_model = os.environ.get(
            "GUARD_NEWSLETTER_V2_VISION_MODEL", "gpt-4o"
        )
        # One process-wide HTTP client + instrumented provider + engine,
        # reused across windows (closed in the lifespan shutdown).
        newsletter_v2_http_client = _httpx.AsyncClient(timeout=120)
        newsletter_v2_engine = NewsletterV2Engine(
            RecordingNewsletterProvider(
                _GmtProvider(
                    newsletter_v2_http_client,
                    api_key=os.environ.get("OPENAI_API_KEY", "")
                    or "dummy-key-for-boot",
                    model=newsletter_v2_model,
                    prompt_caching=_guard_judge_flag(
                        "GUARD_NEWSLETTER_V2_PROMPT_CACHING_ENABLED"
                    ),
                ),
                ai_usage_recorder,
            ),
            max_posts_per_call=newsletter_v2_batch_size,
        )

        async def _newsletter_v2_image_summary(
            image_bytes: bytes, mime_type: str, child_user_id: str | None
        ) -> Any:
            from echo_v2.services.media_summarizer import summarize_image_bytes

            return await summarize_image_bytes(
                client=openai_client,
                model=newsletter_v2_vision_model,
                image_bytes=image_bytes,
                mime_type=mime_type,
                child_user_id=child_user_id,
                recorder=ai_usage_recorder,
            )

        # The link-evidence PRODUCER: the Media Enricher owns claiming,
        # retries, backoff and persistence (one enrichment mechanism);
        # this engine only inspects. Configured with the V2 service's
        # longer link backoff so fetch retries match the link cadence.
        newsletter_v2_link_producer = LinkEvidenceProducer(
            shared_cache=PostgresNewsletterSharedLinkCache(
                repos.session_factory,
                success_ttl=_timedelta(
                    days=float(
                        os.environ.get("GUARD_NEWSLETTER_LINK_SUCCESS_TTL_DAYS", "7")
                    )
                ),
                failure_ttl=_timedelta(
                    hours=float(
                        os.environ.get("GUARD_NEWSLETTER_LINK_FAILURE_TTL_HOURS", "24")
                    )
                ),
            ),
            image_bytes_summarizer=_newsletter_v2_image_summary,
            media_summarizer=media_summarizer,
            fetcher=SafeFetcher(
                timeout_seconds=float(
                    os.environ.get("GUARD_NEWSLETTER_LINK_FETCH_TIMEOUT_SECONDS", "30")
                )
            ),
            inspection_version=os.environ.get(
                "GUARD_NEWSLETTER_LINK_INSPECTION_VERSION",
                DEFAULT_LINK_EVIDENCE_VERSION,
            ),
            links_per_message=int(
                os.environ.get("GUARD_NEWSLETTER_LINK_MAX_PER_MESSAGE", "10")
            ),
            images_per_link=int(
                os.environ.get("GUARD_NEWSLETTER_LINK_IMAGES_PER_LINK", "2")
            ),
            pipeline_events=repos.pipeline_events,
        )
        # The V2 enrichment service extends the Media Enricher with the
        # link-evidence producer: media enrichments (images, videos,
        # audio, documents) run as before, and messages with URLs gain a
        # structured LINK_EVIDENCE row under its own enrichment version
        # (one enrichment mechanism, multiple consumers).
        newsletter_v2_enrichment = MediaEnrichmentService(
            message_repo=repos.messages,
            enrichment_repo=repos.message_enrichments,
            transcriber=transcriber,
            media_summarizer=media_summarizer,
            media_url_resolver=media_url_resolver,
            enrichment_version=os.environ.get(
                "MEDIA_ENRICHMENT_VERSION", "2026-10-17.1"
            ),
            lease_seconds=int(os.environ.get("MEDIA_ENRICHMENT_LEASE_SECONDS", "300")),
            pipeline_events=repos.pipeline_events,
            video_enrichment_version=(
                os.environ.get("VIDEO_ENRICHMENT_VERSION", "2026-10-23.video.1")
                if gemini_video_enabled
                else None
            ),
            video_link_enabled=False,
            derived_text_transform=derived_text_pseudonymizer,
            link_evidence_producer=newsletter_v2_link_producer,
            link_evidence_version=os.environ.get(
                "GUARD_NEWSLETTER_LINK_INSPECTION_VERSION",
                DEFAULT_LINK_EVIDENCE_VERSION,
            ),
            # Retries back off on the link cadence, not the media
            # cadence (the shared cache makes retries cheap): the V2
            # service's rows are dominated by link fetches.
            retry_base_seconds=int(
                os.environ.get("GUARD_NEWSLETTER_LINK_RETRY_BASE_SECONDS", "600")
            ),
            max_attempts=int(os.environ.get("GUARD_NEWSLETTER_LINK_MAX_ATTEMPTS", "5")),
        )
        newsletter_v2_processor = GuardNewsletterV2Processor(
            message_repo=repos.messages,
            engine=newsletter_v2_engine,
            post_repo=PostgresNewsletterPostRepository(repos.session_factory),
            timezone_resolver=_ChildTimezoneResolver(),
            enrichment_service=newsletter_v2_enrichment,
            max_new_posts=int(os.environ.get("GUARD_MAX_NEW_MESSAGES", "40")),
            max_analyzer_attempts=int(
                os.environ.get(
                    "GUARD_NEWSLETTER_V2_MAX_ANALYZER_ATTEMPTS",
                    str(DEFAULT_NEWSLETTER_V2_MAX_ANALYZER_ATTEMPTS),
                )
            ),
        )
    elif guard_newsletter_analyzer_enabled:
        from echo_v2.services.guard_newsletter_analyzer import NewsletterAnalyzer
        from echo_v2.services.guard_newsletter_processor import (
            GuardNewsletterProcessor,
        )

        newsletter_processor = GuardNewsletterProcessor(
            message_repo=repos.messages,
            analyzer=NewsletterAnalyzer(
                client=openai_client,
                model=newsletter_model,
                recorder=ai_usage_recorder,
            ),
            timezone_resolver=_ChildTimezoneResolver(),
            enrichment_service=media_enrichment,
            max_messages=int(os.environ.get("GUARD_SIMPLE_MESSAGE_CAP", "50")),
            max_new_messages=int(os.environ.get("GUARD_MAX_NEW_MESSAGES", "40")),
            identity_mode=guard_identity_mode,
        )
    guard_analysis_concurrency = int(os.environ.get("GUARD_ANALYSIS_CONCURRENCY", "1"))
    simple_worker = GuardSimpleAnalysisWorker(
        state_repo=repos.guard_chat_state,
        processor=simple_processor,
        commit_repo=repos.guard_simple_assessments,
        users=user_repo,
        exposure_repo=repos.guard_exposure_assessments,
        chat_lock=PostgresGuardChatLock(repos.session_factory),
        analysis_concurrency=guard_analysis_concurrency,
        poll_interval_seconds=float(
            os.environ.get("GUARD_SIMPLE_ANALYSIS_POLL_INTERVAL", "10")
        ),
        excluded_chat_ids=excluded_chat_ids,
        pipeline_events=repos.pipeline_events,
        security_judge=security_judge,
        exposure_judge=exposure_judge,
        newsletter_judge=newsletter_judge,
        cognitive_judge=cognitive_judge,
        security_judge_sample_rate=security_judge_sample_rate,
        exposure_judge_sample_rate=exposure_judge_sample_rate,
        newsletter_judge_sample_rate=newsletter_judge_sample_rate,
        cognitive_judge_sample_rate=cognitive_judge_sample_rate,
        newsletter_processor=newsletter_processor,
        newsletter_v2_processor=newsletter_v2_processor,
        universal_processor=universal_processor,
        random_audit_sample_rate=_guard_judge_rate(
            "GUARD_JUDGE_RANDOM_AUDIT_SAMPLE_RATE", 0.05
        ),
        potential_missed_queue_id=os.environ.get(
            "GUARD_JUDGE_POTENTIAL_MISSED_QUEUE_ID", ""
        ),
        disagreement_queue_id=os.environ.get("GUARD_JUDGE_DISAGREEMENT_QUEUE_ID", ""),
        random_audit_queue_id=os.environ.get("GUARD_JUDGE_RANDOM_AUDIT_QUEUE_ID", ""),
        langsmith_project_id=os.environ.get("LANGSMITH_PROJECT_ID", ""),
        judge_evaluations=repos.guard_judge_evaluations,
        daily_cost_limit_usd=judge_daily_cost_limit,
        judge_job_lease_seconds=judge_lease_seconds,
        judge_retention_days=judge_retention_days,
    )
    from echo_v2.services.guard_analyzer import (
        GUARD_ANALYZER_VERSION,
        GUARD_PROMPT_VERSION,
    )
    from echo_v2.services.guard_eval_gold import load_guard_gold
    from echo_v2.services.guard_live_compare import GuardLiveCompareRunner
    from echo_v2.services.guard_live_compare_service import GuardLiveCompareService
    from echo_v2.services.guard_taxonomy import GUARD_TAXONOMY_VERSION

    guard_live_compare = GuardLiveCompareService(
        repository=repos.guard_eval,
        gold=load_guard_gold(),
        runner=GuardLiveCompareRunner(
            analyzer=guard_analyzer,
            model=guard_model,
            prompt_version=GUARD_PROMPT_VERSION,
            analyzer_version=GUARD_ANALYZER_VERSION,
            taxonomy_version=GUARD_TAXONOMY_VERSION,
        ),
        max_active_runs=int(os.environ.get("GUARD_EVAL_MAX_ACTIVE_RUNS", "2")),
        daily_limit=int(os.environ.get("GUARD_EVAL_DAILY_LIMIT", "30")),
        requester_limit=int(os.environ.get("GUARD_EVAL_REQUESTER_LIMIT", "3")),
        requester_window_seconds=int(
            os.environ.get("GUARD_EVAL_REQUESTER_WINDOW_SECONDS", "3600")
        ),
        stale_after_seconds=int(
            os.environ.get("GUARD_EVAL_STALE_AFTER_SECONDS", "1800")
        ),
    )
    chat_analysis_enabled = os.environ.get(
        "CHAT_ANALYSIS_ENABLED", "false"
    ).lower() in (
        "1",
        "true",
        "yes",
    )

    # --- digest worker (NOT started by default — DIGEST_ENABLED) -------------
    from echo_v2.persistence.contacts import PostgresContactRepository
    from echo_v2.services.digest_worker import DigestWorker
    from echo_v2.services.waiting_for_me_view import ContactNameResolver
    from echo_v2.services.waiting_list_query import WaitingListQueryService
    from echo_v2.services.waiting_list_token_service import WaitingListTokenService

    contact_repo = PostgresContactRepository(repos.session_factory)

    # --- waiting-list web app (token service + query service) ---------------
    token_service = WaitingListTokenService(
        repos.waiting_list_sessions,
        ttl_hours=int(os.environ.get("ECHO_WAITING_LIST_TOKEN_TTL_HOURS", "48")),
    )

    from echo_v2.services.guard_alert_service import GuardAlertService
    from echo_v2.services.guard_exposure_delivery_service import ExposureDeliveryService
    from echo_v2.services.parent_attention_delivery_service import (
        ParentAttentionDeliveryService,
    )

    guard_alert_service = GuardAlertService(
        links=repos.guardian_child_links,
        users=user_repo,
        token_service=token_service,
        unit_of_work=repos.unit_of_work,
        alerts=repos.guard_alerts,
        analyses=repos.guard_analysis_results,
        base_url=webhook_base_url,
        enabled=guard_alerts_enabled,
        template_name=os.environ.get("GUARD_ALERT_TEMPLATE_NAME", "guard_alert_v1"),
        template_language=os.environ.get("GUARD_ALERT_TEMPLATE_LANGUAGE", "he"),
        quiet_period_seconds=int(
            os.environ.get("GUARD_ALERT_EPISODE_QUIET_SECONDS", "1800")
        ),
        notify_ttl_seconds=int(
            os.environ.get("GUARD_ALERT_NOTIFY_TTL_SECONDS", "3600")
        ),
        urgent_ttl_seconds=int(os.environ.get("GUARD_ALERT_URGENT_TTL_SECONDS", "900")),
    )
    exposure_delivery = ExposureDeliveryService(
        links=repos.guardian_child_links,
        users=user_repo,
        security_assessments=repos.guard_simple_assessments,
        delivery=repos.guard_exposure_delivery,
        actions=repos.scheduled_actions,
        scheduling=scheduling_service,
        template_name=os.environ.get(
            "GUARD_EXPOSURE_ALERT_TEMPLATE_NAME", "guard_exposure_alert_he"
        ),
        template_language=os.environ.get(
            "GUARD_EXPOSURE_ALERT_TEMPLATE_LANGUAGE", "he"
        ),
        feedback_template_name=(
            guard_feedback_exposure_template_name
            if guard_feedback_templates_effective
            else None
        ),
        enabled=os.environ.get("GUARD_EXPOSURE_DELIVERY_ENABLED", "false").lower()
        in ("1", "true", "yes"),
    )
    parent_attention_delivery = ParentAttentionDeliveryService(
        links=repos.guardian_child_links,
        users=user_repo,
        delivery=repos.parent_attention_delivery,
        outcomes=repos.parent_attention_delivery_outcomes,
        assessments=repos.guard_simple_assessments,
        actions=repos.scheduled_actions,
        scheduling=scheduling_service,
        exposure_precedence=exposure_delivery,
        template_name=os.environ.get(
            "GUARD_SECURITY_ALERT_TEMPLATE_NAME", "guard_security_alert_he"
        ),
        template_language=os.environ.get(
            "GUARD_SECURITY_ALERT_TEMPLATE_LANGUAGE", "he"
        ),
        feedback_template_name=(
            guard_feedback_security_template_name
            if guard_feedback_templates_effective
            else None
        ),
        enabled=os.environ.get("GUARD_SIMPLE_DELIVERY_ENABLED", "false").lower()
        in ("1", "true", "yes"),
    )
    simple_worker.set_delivery(parent_attention_delivery)
    simple_worker.set_exposure_delivery(exposure_delivery)

    # --- Incident Tracker (Layer 2/3) — semantic dedup for parent notifications
    from echo_v2.services.incident_matcher import IncidentMatcher
    from echo_v2.services.incident_tracker import IncidentTracker

    incident_tracker_enabled = os.environ.get(
        "GUARD_INCIDENT_TRACKER_ENABLED", "false"
    ).lower() in ("1", "true", "yes")
    incident_tracker: IncidentTracker | None = None
    if incident_tracker_enabled:
        incident_matcher = IncidentMatcher(
            client=openai_client,
            model=os.environ.get(
                "INCIDENT_MATCHER_LLM_MODEL",
                os.environ.get("GUARD_LLM_MODEL_NAME", "gpt-4.1"),
            ),
            recorder=ai_usage_recorder,
        )
        incident_tracker = IncidentTracker(
            matcher=incident_matcher,
            incidents=repos.alerted_incidents,
            links=repos.guardian_child_links,
            users=user_repo,
            scheduling=repos.scheduled_actions,
            unit_of_work_factory=repos.unit_of_work,
            security_template_name=os.environ.get(
                "GUARD_SECURITY_ALERT_TEMPLATE_NAME", "guard_security_alert_he"
            ),
            security_template_language=os.environ.get(
                "GUARD_SECURITY_ALERT_TEMPLATE_LANGUAGE", "he"
            ),
            exposure_template_name=os.environ.get(
                "GUARD_EXPOSURE_ALERT_TEMPLATE_NAME", "guard_exposure_alert_he"
            ),
            exposure_template_language=os.environ.get(
                "GUARD_EXPOSURE_ALERT_TEMPLATE_LANGUAGE", "he"
            ),
            security_feedback_template_name=(
                guard_feedback_security_template_name
                if guard_feedback_templates_effective
                else None
            ),
            exposure_feedback_template_name=(
                guard_feedback_exposure_template_name
                if guard_feedback_templates_effective
                else None
            ),
            newsletter_template_name=os.environ.get(
                "GUARD_NEWSLETTER_ALERT_TEMPLATE_NAME", "guard_newsletter_alert_he"
            ),
            newsletter_template_language=os.environ.get(
                "GUARD_NEWSLETTER_ALERT_TEMPLATE_LANGUAGE", "he"
            ),
            newsletter_feedback_template_name=(
                guard_feedback_newsletter_template_name
                if guard_feedback_templates_effective
                else None
            ),
            close_after_hours=int(
                os.environ.get("GUARD_INCIDENT_CLOSE_AFTER_HOURS", "24")
            ),
            recurrence_link_window_days=int(
                os.environ.get("GUARD_INCIDENT_RECURRENCE_WINDOW_DAYS", "30")
            ),
            enabled=True,
        )
        simple_worker.set_incident_evaluator(incident_tracker)
        _logger.info("Incident Tracker enabled (semantic dedup)")

    async def _guard_send_validator(payload: dict[str, object]) -> bool:
        if incident_tracker is not None and (
            payload.get("kind") == "guard_parent_attention"
            or payload.get("kind") == "guard_exposure_alert"
            or payload.get("kind") == "guard_newsletter_alert"
        ):
            return await incident_tracker.validate_before_send(payload)
        if payload.get("kind") == "guard_exposure_alert":
            return await exposure_delivery.validate_before_send(payload)
        return await parent_attention_delivery.validate_before_send(payload)

    if guard_simple_enabled:
        scheduling_service.set_guard_send_validator(_guard_send_validator)
    else:
        guard_worker.set_alert_processor(guard_alert_service)
        scheduling_service.set_guard_send_validator(
            guard_alert_service.validate_before_send
        )
    # Scheduler-time v2 template selection: already-queued feedback-enabled
    # actions fall back to their embedded old template whenever feedback
    # handling is disabled or its configuration is invalid at execution
    # time — no feedback buttons are sent without a functioning handler.
    scheduling_service.set_guard_feedback_template_active(
        lambda: guard_feedback_templates_effective
    )

    # --- Guard parent feedback handler (Phase 1) ---------------------------
    from echo_v2.services.guard_parent_feedback_handler import (
        GuardParentFeedbackHandler,
    )
    from echo_v2.services.guard_parent_feedback_review_worker import (
        GuardParentFeedbackReviewWorker,
    )

    # The handler is always wired so the entire guard:feedback namespace is
    # consumed consistently; its enabled flag controls processing.
    guard_parent_feedback_handler = GuardParentFeedbackHandler(
        user_resolver=flow_service._user_resolver,
        actions=repos.scheduled_actions,
        idempotency=repos.idempotency,
        uow_factory=repos.unit_of_work,
        feedback_template_names={
            guard_feedback_security_template_name,
            guard_feedback_exposure_template_name,
            guard_feedback_newsletter_template_name,
        },
        retention_days=guard_feedback_retention_days or 0,
        enabled=guard_parent_feedback_enabled,
        review_enabled=guard_feedback_review_enabled,
    )

    # --- Guard parent feedback review worker ---------------------------------
    # Delivers accepted negative feedback to the dedicated LangSmith
    # annotation queue. Fully asynchronous — a LangSmith outage never
    # touches the webhook path. Works with LANGSMITH_TRACING=false (runs
    # are created explicitly, not via production tracing).
    guard_parent_feedback_review_worker: GuardParentFeedbackReviewWorker | None = None
    if guard_feedback_review_enabled:
        from echo_v2.services.guard_parent_feedback_review_payload import (
            GuardFeedbackReviewContextResolver,
            PostgresLatestEnrichmentReader,
        )

        def _review_langsmith_client() -> Any:
            from langsmith import Client

            return Client(
                api_key=os.environ.get("LANGSMITH_API_KEY", ""),
                hide_inputs=False,
                hide_outputs=False,
            )

        guard_parent_feedback_review_worker = GuardParentFeedbackReviewWorker(
            jobs=repos.guard_parent_feedback_reviews,
            actions=repos.scheduled_actions,
            feedback=repos.guard_parent_feedback,
            context_resolver=GuardFeedbackReviewContextResolver(
                security_assessments=repos.guard_simple_assessments,
                exposure_assessments=repos.guard_exposure_assessments,
                judge_evaluations=repos.guard_judge_evaluations,
                messages=repos.messages,
                enrichment_reader=PostgresLatestEnrichmentReader(repos.session_factory),
                newsletter_assessments=repos.guard_simple_assessments,
            ),
            langsmith_client_factory=_review_langsmith_client,
            queue_id=guard_feedback_review_queue_id,
            project_name=guard_feedback_review_project,
            feedback_retention_days=guard_feedback_retention_days or 0,
            review_retention_days=guard_feedback_review_retention_days or 90,
            poll_interval_seconds=guard_feedback_review_poll_seconds,
        )

    # Shared name resolver — used by the query service (for current_views)
    # and by the action service (for contact creation fallback).
    name_resolver = ContactNameResolver(
        chat_state_repo=repos.chat_state,
        message_repo=repos.messages,
        contact_repo=contact_repo,
    )
    query_service = WaitingListQueryService(
        active_repo=repos.wfm_active,
        chat_state_repo=repos.chat_state,
        mute_repo=repos.chat_mutes,
        message_repo=repos.messages,
        contact_repo=contact_repo,
        result_repo=repos.wfm_results,
    )

    async def user_provider() -> list[tuple[str, str, str | None, str | None]]:
        """Return fully onboarded active users as (user_id, phone, timezone, first_name)."""
        from sqlalchemy import select

        from echo_v2.persistence.orm import UserRow

        async with repos.session_factory() as session:
            # account_status defaults to 'active' at INSERT and has no
            # writer; onboarding_status='active' is the real usable-account
            # signal. Without it, half-onboarded users (e.g. an abandoned
            # provisioning attempt) are swept into the daily digest run.
            stmt = select(UserRow).where(
                UserRow.account_status == "active",
                UserRow.onboarding_status == "active",
            )
            rows = (await session.execute(stmt)).scalars().all()
            return [(str(r.id), r.phone_number, r.timezone, r.first_name) for r in rows]

    digest_worker = DigestWorker(
        digest_repo=repos.daily_digests,
        query_service=query_service,
        bot=d360_client,
        user_provider=user_provider,
        token_service=token_service,
        poll_interval_seconds=float(os.environ.get("DIGEST_POLL_INTERVAL", "300")),
        template_name=os.environ.get("DIGEST_TEMPLATE_NAME", "morning_waiting_digest5"),
    )
    digest_enabled = os.environ.get("DIGEST_ENABLED", "false").lower() in (
        "1",
        "true",
        "yes",
    )

    # --- daily stats worker (Guard reporting) -------------------------------
    from echo_v2.services.reporting.daily_stats_worker import DailyStatsWorker
    from echo_v2.services.reporting.guard_reporting_service import (
        GuardReportingService,
        ReportingConfig,
    )

    reporting_config = ReportingConfig(
        default_timezone=os.environ.get("GUARD_REPORTING_TIMEZONE", "Asia/Jerusalem"),
    )
    guard_reporting_service = GuardReportingService(
        session_factory=repos.session_factory,
        daily_stats_repo=repos.guard_daily_stats,
        config=reporting_config,
    )
    daily_stats_worker = DailyStatsWorker(
        session_factory=repos.session_factory,
        reporting_service=guard_reporting_service,
        daily_stats_repo=repos.guard_daily_stats,
        poll_interval_seconds=float(
            os.environ.get("GUARD_REPORTING_POLL_INTERVAL", "300")
        ),
        default_timezone=os.environ.get("GUARD_REPORTING_TIMEZONE", "Asia/Jerusalem"),
    )
    daily_stats_enabled = os.environ.get(
        "GUARD_REPORTING_ENABLED", "false"
    ).lower() in ("1", "true", "yes")

    # --- alert checker (DB error monitoring → WhatsApp) ---------------------
    from echo_v2.observability.alert_checker import AlertChecker

    owner_phone = os.environ.get("ECHO_OWNER_PHONE", "")
    alert_checker: AlertChecker | None = None
    if owner_phone:
        alert_checker = AlertChecker(
            bot=d360_client,
            owner_phone=owner_phone,
            session_factory=repos.session_factory,
            poll_interval_seconds=float(os.environ.get("ALERT_POLL_INTERVAL", "300")),
        )
        _logger.info("alert checker enabled for %s", owner_phone)
    else:
        _logger.warning("alert checker disabled (need ECHO_OWNER_PHONE)")

    # --- feedback flyloop (actions + feedback on waiting items) -------------
    from echo_v2.services.feedback_handler import FeedbackHandler
    from echo_v2.services.feedback_service import (
        WaitingForMeActionService,
        WaitingForMeFeedbackService,
    )

    # --- snooze reminder scheduling (via existing scheduler infra) ---------
    async def user_phone_lookup(user_id: str) -> str | None:
        from sqlalchemy import select

        from echo_v2.persistence.orm import UserRow

        async with repos.session_factory() as session:
            stmt = select(UserRow.phone_number).where(UserRow.id == user_id)
            result = await session.execute(stmt)
            row = result.first()
            return row[0] if row else None

    async def chat_name_lookup(user_id: str, chat_id: str) -> str | None:
        chat = await repos.chat_state.get(user_id, chat_id)
        return chat.chat_name if chat else None

    action_service = WaitingForMeActionService(
        active_repo=repos.wfm_active,
        action_repo=repos.wfm_actions,
        mute_repo=repos.chat_mutes,
        feedback_repo=repos.wfm_feedback,
        result_repo=repos.wfm_results,
        scheduling_service=scheduling_service,
        user_phone_lookup=user_phone_lookup,
        chat_name_lookup=chat_name_lookup,
        token_service=token_service,
        reminder_template_name=os.environ.get(
            "SNOOZE_REMINDER_TEMPLATE_NAME", "snooze_reminder_v1"
        ),
        click_repo=repos.chat_not_interested_clicks,
    )
    feedback_service = WaitingForMeFeedbackService(
        feedback_repo=repos.wfm_feedback,
        result_repo=repos.wfm_results,
    )
    feedback_handler = FeedbackHandler(
        bot=d360_client,
        action_service=action_service,
        feedback_service=feedback_service,
        active_repo=repos.wfm_active,
        result_repo=repos.wfm_results,
        chat_state_repo=repos.chat_state,
        message_repo=repos.messages,
        contact_repo=contact_repo,
        mute_repo=repos.chat_mutes,
        user_resolver=flow_service._user_resolver,
        query_service=query_service,
        token_service=token_service,
        base_url=webhook_base_url,
        guardian_child_links=repos.guardian_child_links,
    )

    # --- waiting-list mini web app (service + router) -----------------------
    from echo_v2.app.guard_analytics_routes import build_guard_analytics_router
    from echo_v2.app.guard_debug_routes import build_guard_debug_router
    from echo_v2.app.guard_demo_routes import build_guard_demo_router
    from echo_v2.app.guard_operations_routes import build_guard_operations_router
    from echo_v2.app.guard_parent_alert_routes import build_guard_parent_alert_router
    from echo_v2.app.waiting_list_routes import build_waiting_list_router
    from echo_v2.services.debug_analysis_service import DebugAnalysisService
    from echo_v2.services.guard_parent_alert_service import GuardParentAlertService
    from echo_v2.services.guard_review_service import GuardReviewService
    from echo_v2.services.guard_simple_telemetry_service import (
        GuardSimpleTelemetryService,
    )
    from echo_v2.services.ops_center_service import OpsCenterService
    from echo_v2.services.ops_error_view import OpsErrorView, OpsErrorViewSettings
    from echo_v2.services.ops_health_rules import OpsHealthRules
    from echo_v2.services.reporting.cost_analytics_service import (
        CostAnalyticsService,
    )
    from echo_v2.services.waiting_list_action_service import WaitingListActionService

    waiting_list_service = WaitingListActionService(
        token_service=token_service,
        query_service=query_service,
        action_service=action_service,
        action_repo=repos.wfm_actions,
        chat_state_repo=repos.chat_state,
        message_repo=repos.messages,
        contact_repo=contact_repo,
        resolver=name_resolver,
        result_repo=repos.wfm_results,
        scheduling_service=scheduling_service,
        active_repo=repos.wfm_active,
        user_info_resolver=user_repo,
    )
    debug_service = DebugAnalysisService(
        token_service=token_service,
        chat_state_repo=repos.chat_state,
        result_repo=repos.wfm_results,
        excluded_chat_ids=excluded_chat_ids,
    )
    waiting_list_router = build_waiting_list_router(
        token_service=token_service,
        waiting_list_service=waiting_list_service,
        bot_phone=bot_phone,
        debug_service=debug_service,
    )
    guard_parent_alert_service = GuardParentAlertService(
        token_service=token_service,
        alerts=repos.guard_alerts,
        users=user_repo,
    )
    guard_parent_alert_router = build_guard_parent_alert_router(
        token_service=token_service,
        service=guard_parent_alert_service,
    )
    guard_review_service = GuardReviewService(
        token_service=token_service,
        links=repos.guardian_child_links,
        analyses=repos.guard_analysis_results,
        feedback=repos.guard_feedback,
        messages=repos.messages,
    )
    guard_debug_router = build_guard_debug_router(service=guard_review_service)
    guard_activity_service = GuardSimpleTelemetryService(
        token_service=token_service,
        links=repos.guardian_child_links,
        users=user_repo,
        chat_states=repos.guard_chat_state,
        assessments=repos.guard_simple_assessments,
        exposure_assessments=repos.guard_exposure_assessments,
        outcomes=repos.parent_attention_delivery_outcomes,
        actions=repos.scheduled_actions,
        messages=repos.messages,
        incidents=repos.alerted_incidents,
    )
    admin_user_ids = frozenset(
        user_id.strip()
        for user_id in os.environ.get("GUARD_OPERATIONS_ADMIN_USER_IDS", "").split(",")
        if user_id.strip()
    )
    # --- Echo Operations Center (read-only, admin-only) ---------------------
    # One snapshot for the whole platform: providers, WAHA workers, per-user
    # monitoring health, ingestion, media, Guard analysis, notifications,
    # costs, errors. Replaces the old Baileys-only GuardAdminDashboardService.
    ops_center_settings = _ops_center_settings_from_env(waha_settings)
    # Cognitive runtime panel metadata — the constants are imported only in
    # cognitive modes so legacy/universal startup never depends on the
    # guardmyteen_ai package (installed only on Python >= 3.12).
    if guard_cognitive_mode or guard_cognitive_shadow_mode:
        from echo_v2.services.guard_cognitive_analyzer import (
            COGNITIVE_GUARD_ANALYZER_VERSION,
            COGNITIVE_GUARD_PROMPT_VERSION,
            COGNITIVE_PACKAGE_REVISION,
        )

        cognitive_prompt_hashes: dict[str, str] = cognitive_analyzer.prompt_hashes
        cognitive_prompt_sha256 = cognitive_analyzer.prompt_manifest_sha256
    else:
        COGNITIVE_GUARD_ANALYZER_VERSION = ""
        COGNITIVE_GUARD_PROMPT_VERSION = ""
        COGNITIVE_PACKAGE_REVISION = ""
        cognitive_prompt_hashes = {}
        cognitive_prompt_sha256 = ""
    ops_center_service = OpsCenterService(
        session_factory=repos.session_factory,
        upgrade_monitor_enabled=waha_settings.upgrade_monitor_enabled,
        excluded_chat_ids=excluded_chat_ids,
        settings=ops_center_settings,
        pricing=pricing_service,
        ai_runtime_config={
            # The process's active analysis mode — the dashboards default
            # their presentation to it (legacy | universal |
            # cognitive_shadow | cognitive).
            "active_mode": guard_analysis_mode,
            "universal": {
                "enabled": guard_universal_mode and not guard_cognitive_mode,
                "provider": "openai",
                "model": universal_model,
                "reasoning_effort": None,
                "prompt_version": UNIVERSAL_GUARD_PROMPT_VERSION,
                "analyzer_version": UNIVERSAL_GUARD_ANALYZER_VERSION,
                "schedule_seconds": float(
                    os.environ.get("GUARD_SIMPLE_ANALYSIS_POLL_INTERVAL", "10")
                ),
                "context_window_messages": int(
                    os.environ.get("GUARD_SIMPLE_MESSAGE_CAP", "50")
                ),
                "thresholds": None,
            },
            "cognitive": {
                # Populated only in cognitive modes; in shadow mode the
                # Universal analyzer stays authoritative (see "universal").
                "enabled": guard_cognitive_mode or guard_cognitive_shadow_mode,
                "shadow": guard_cognitive_shadow_mode,
                "provider": "openai",
                "model": os.environ.get("GUARD_COGNITIVE_LLM_MODEL", "gpt-6-luna"),
                "reasoning_effort": None,
                "prompt_version": COGNITIVE_GUARD_PROMPT_VERSION,
                "analyzer_version": COGNITIVE_GUARD_ANALYZER_VERSION,
                "package_revision": COGNITIVE_PACKAGE_REVISION,
                "prompt_hashes": cognitive_prompt_hashes,
                "prompt_sha256": cognitive_prompt_sha256,
                "schedule_seconds": float(
                    os.environ.get("GUARD_SIMPLE_ANALYSIS_POLL_INTERVAL", "10")
                ),
                "context_window_messages": int(
                    os.environ.get("GUARD_SIMPLE_MESSAGE_CAP", "50")
                ),
                "thresholds": None,
                "timeout_seconds": float(
                    os.environ.get("GUARD_COGNITIVE_TIMEOUT_SECONDS", "300")
                ),
                "max_calls_per_batch": int(
                    os.environ.get("GUARD_COGNITIVE_MAX_CALLS", "250")
                ),
                "max_concurrency": int(
                    os.environ.get("GUARD_COGNITIVE_MAX_CONCURRENCY", "8")
                ),
            },
            "security": {
                "enabled": guard_simple_enabled and not guard_universal_mode,
                "provider": "openai",
                "model": security_model,
                "reasoning_effort": None,
                "prompt_version": SIMPLE_GUARD_PROMPT_VERSION,
                "analyzer_version": SIMPLE_GUARD_ANALYZER_VERSION,
                "schedule_seconds": float(
                    os.environ.get("GUARD_SIMPLE_ANALYSIS_POLL_INTERVAL", "10")
                ),
                "context_window_messages": int(
                    os.environ.get("GUARD_SIMPLE_MESSAGE_CAP", "50")
                ),
                "thresholds": None,
            },
            "exposure": {
                "enabled": guard_simple_enabled and not guard_universal_mode,
                "provider": "openai",
                "model": exposure_model,
                "reasoning_effort": None,
                "prompt_version": EXPOSURE_GUARD_PROMPT_VERSION,
                "analyzer_version": EXPOSURE_GUARD_ANALYZER_VERSION,
                "schedule_seconds": float(
                    os.environ.get("GUARD_SIMPLE_ANALYSIS_POLL_INTERVAL", "10")
                ),
                "context_window_messages": int(
                    os.environ.get("GUARD_SIMPLE_MESSAGE_CAP", "50")
                ),
                "thresholds": None,
            },
            "newsletter": {
                "enabled": guard_newsletter_analyzer_enabled,
                "provider": "openai",
                "model": newsletter_model,
                "reasoning_effort": None,
                "prompt_version": NEWSLETTER_GUARD_PROMPT_VERSION,
                "analyzer_version": NEWSLETTER_GUARD_ANALYZER_VERSION,
                "schedule_seconds": newsletter_quiet_period_seconds,
                "context_window_messages": int(
                    os.environ.get("GUARD_SIMPLE_MESSAGE_CAP", "50")
                ),
                "thresholds": None,
            },
            "wfm": {
                "enabled": chat_analysis_enabled,
                "provider": "openai",
                "model": wfm_model,
                "reasoning_effort": None,
                "prompt_version": WFM_PROMPT_VERSION,
                "analyzer_version": WFM_ANALYZER_VERSION,
                "schedule_seconds": float(
                    os.environ.get("CHAT_ANALYSIS_POLL_INTERVAL", "60")
                ),
                "context_window_messages": {
                    "before_last_outbound": 5,
                    "without_outbound": 20,
                },
                "thresholds": None,
            },
            "wfm_judge": {
                "enabled": wfm_judge_enabled,
                "provider": "openai",
                "model": os.environ.get("JUDGE_MODEL_NAME", "gpt-5.4"),
                "quality_persistence": False,
            },
            "media": {
                "video_enabled": gemini_video_enabled and video_summarizer is not None,
                "video_model": getattr(video_summarizer, "_model", None),
                "video_link_enabled": video_link_enabled,
                "transcriber_enabled": transcriber is not None,
                "transcriber_model": getattr(transcriber, "model", None),
            },
        },
    )
    guard_judges_service = GuardJudgesService(
        session_factory=repos.session_factory,
        security=GuardJudgeRuntimeConfig(
            enabled=security_judge is not None,
            sampling_rate=security_judge_sample_rate,
            provider=judge_provider,
            model=security_judge_model,
            reasoning_effort=security_reasoning_effort,
            timeout_seconds=judge_timeout,
            max_retries=judge_retries,
            snapshot_retention_days=judge_retention_days,
        ),
        exposure=GuardJudgeRuntimeConfig(
            enabled=exposure_judge is not None,
            sampling_rate=exposure_judge_sample_rate,
            provider=judge_provider,
            model=exposure_judge_model,
            reasoning_effort=exposure_reasoning_effort,
            timeout_seconds=judge_timeout,
            max_retries=judge_retries,
            snapshot_retention_days=judge_retention_days,
        ),
        newsletter=GuardJudgeRuntimeConfig(
            enabled=newsletter_judge is not None,
            sampling_rate=newsletter_judge_sample_rate,
            provider=judge_provider,
            model=newsletter_judge_model,
            reasoning_effort=newsletter_reasoning_effort,
            timeout_seconds=judge_timeout,
            max_retries=judge_retries,
            snapshot_retention_days=judge_retention_days,
        ),
        cognitive=GuardJudgeRuntimeConfig(
            enabled=cognitive_judge is not None,
            sampling_rate=cognitive_judge_sample_rate,
            provider=judge_provider,
            model=cognitive_judge_model,
            reasoning_effort=cognitive_judge_reasoning_effort,
            timeout_seconds=judge_timeout,
            max_retries=judge_retries,
            snapshot_retention_days=judge_retention_days,
        ),
        daily_cost_limit_usd=judge_daily_cost_limit,
        langsmith_workspace_id=os.environ.get(
            "LANGSMITH_WORKSPACE_ID", os.environ.get("LANGSMITH_TENANT_ID", "")
        ),
        langsmith_project_id=os.environ.get("LANGSMITH_PROJECT_ID", ""),
    )
    from echo_v2.services.guard_review_sampling import (
        GuardReviewSamplingPolicy,
        GuardReviewSamplingService,
    )

    guard_review_sampling_service = GuardReviewSamplingService(
        session_factory=repos.session_factory,
        policy=GuardReviewSamplingPolicy(
            ff_rate=guard_review_sampling_ff_rate,
            cognitive_no_alert_rate=cognitive_review_sampling_rate,
        ),
        cognitive_enabled=cognitive_review_sampling_enabled,
        glide_active_enabled=glide_active_enabled,
        cognitive_retention_days=judge_retention_days,
        security_retention_days=judge_retention_days,
        exposure_retention_days=judge_retention_days,
    )
    from echo_v2.services.guard_overview_service import GuardOverviewService

    guard_overview_service = GuardOverviewService(
        session_factory=repos.session_factory,
        analysis_mode=guard_analysis_mode,
    )
    from echo_v2.services.guard_regression_candidates import (
        GuardRegressionCandidatesService,
    )

    guard_regression_candidates_service = GuardRegressionCandidatesService(
        session_factory=repos.session_factory,
        decisions_enabled=os.environ.get(
            "GUARD_REGRESSION_CANDIDATES_ENABLED", ""
        ).lower()
        in ("1", "true", "yes"),
    )
    from echo_v2.services.guard_quality_estimation import (
        GuardQualityEstimationService,
    )

    guard_quality_estimation_service = GuardQualityEstimationService(
        session_factory=repos.session_factory,
        sampling=guard_review_sampling_service,
    )
    from echo_v2.services.guard_glide_studies import GuardGlideStudyService

    guard_glide_studies = GuardGlideStudyService(
        session_factory=repos.session_factory,
        quality=guard_quality_estimation_service,
        sampling=guard_review_sampling_service,
    )
    from echo_v2.services.guard_incident_review_service import (
        GuardIncidentReviewService,
    )

    # Incident reviews reconstruct under the reviewed assessment's OWN
    # recorded identity mode (analysis-time diagnostics) — the global
    # GUARD_IDENTITY_MODE configuration is deliberately not plumbed here,
    # so a review never depends on the currently-deployed mode.
    incident_review_service = GuardIncidentReviewService(
        session_factory=repos.session_factory,
        overview=guard_overview_service,
        candidates=guard_regression_candidates_service,
    )
    ops_health_rules = OpsHealthRules(ops_center_settings)
    ops_error_view = OpsErrorView(
        session_factory=repos.session_factory,
        settings=OpsErrorViewSettings(
            waha_message_max_attempts=ops_center_settings.waha_message_max_attempts,
            baileys_message_max_attempts=(
                ops_center_settings.baileys_message_max_attempts
            ),
        ),
    )
    guard_operations_router = build_guard_operations_router(
        service=guard_activity_service,
        token_service=token_service,
        admin_user_ids=admin_user_ids,
        ops_center_service=ops_center_service,
        ops_health_rules=ops_health_rules,
        ops_error_view=ops_error_view,
        guard_judges_service=guard_judges_service,
        guard_review_sampling=guard_review_sampling_service,
        guard_overview_service=guard_overview_service,
        guard_regression_candidates=guard_regression_candidates_service,
        guard_quality_estimation=guard_quality_estimation_service,
        guard_glide_studies=guard_glide_studies if glide_active_enabled else None,
        incident_review_service=incident_review_service,
    )
    guard_demo_router = build_guard_demo_router(live_compare=guard_live_compare)

    # --- Guard admin analytics (daily stats + AI costs) --------------------
    cost_analytics_service = CostAnalyticsService(
        usage_repo=repos.ai_usage_events,
    )
    guard_analytics_router = build_guard_analytics_router(
        reporting_service=guard_reporting_service,
        cost_service=cost_analytics_service,
        token_service=token_service,
        admin_user_ids=admin_user_ids,
    )

    # --- Guard admin health dashboard --------------------------------------
    from echo_v2.app.guard_health_routes import build_guard_health_router
    from echo_v2.services.guard_health_service import GuardHealthService

    guard_feedback_review_queue_url = (
        "https://smith.langchain.com/o/"
        f"{os.environ.get('LANGSMITH_WORKSPACE_ID', 'default')}"
        f"/annotation-queues/{guard_feedback_review_queue_id}"
        if guard_feedback_review_queue_id
        else None
    )
    guard_health_service = GuardHealthService(
        session_factory=repos.session_factory,
        feedback_review_queue_url=guard_feedback_review_queue_url,
    )
    guard_health_router = build_guard_health_router(
        health_service=guard_health_service,
        token_service=token_service,
        admin_user_ids=admin_user_ids,
    )

    # --- Connector ops digests (ingestion + admin browsing) ----------------
    from echo_v2.app.ops_alert_routes import build_ops_alert_router

    ops_alert_router = build_ops_alert_router(
        repository=repos.ops_digests,
        token_service=token_service,
        admin_user_ids=admin_user_ids,
        alert_token=os.environ.get("OPS_ALERT_TOKEN", ""),
    )

    # --- WAHA batch-agent ingestion (Phase 1: durable inbox + registry) ----
    from echo_v2.app.waha_routes import build_waha_router
    from echo_v2.persistence.postgres_ops_metrics import (
        PostgresOpsMetricsRepository,
    )
    from echo_v2.services.ops_metrics_recorder import OpsMetricsRecorder

    # Best-effort aggregate telemetry (counters + sampled gauges) for the
    # Operations Center. Never on the ingestion critical path: increments
    # are in-memory and flushed by a background task; failures are logged.
    ops_metrics_enabled = os.environ.get("OPS_METRICS_ENABLED", "true").lower() in (
        "1",
        "true",
        "yes",
    )
    ops_metrics_recorder: OpsMetricsRecorder | None = None
    if ops_metrics_enabled:
        ops_metrics_recorder = OpsMetricsRecorder(
            PostgresOpsMetricsRepository(repos.session_factory),
            flush_interval_seconds=float(
                os.environ.get("OPS_METRICS_FLUSH_SECONDS", "60")
            ),
            retention_days=int(os.environ.get("OPS_METRICS_RETENTION_DAYS", "30")),
            retention_cleanup=simple_worker.cleanup_judge_evaluations,
        )

    waha_router = build_waha_router(
        inbox=repos.waha_event_inbox,
        workers=repos.waha_workers,
        token=os.environ.get("WAHA_AGENT_TOKEN", ""),
        max_messages=int(os.environ.get("WAHA_BATCH_MAX_MESSAGES", "200")),
        max_body_bytes=int(
            os.environ.get("WAHA_BATCH_MAX_BODY_BYTES", str(8 * 1024 * 1024))
        ),
        pipeline_events=repos.pipeline_events,
        metrics=ops_metrics_recorder,
        stable_ingestion=stable_waha_ingestion,
    )

    # --- FastAPI app with lifespan (scheduler + worker start/stop with app) --
    scheduler_task: asyncio.Task[None] | None = None
    analysis_worker_task: asyncio.Task[None] | None = None
    guard_worker_task: asyncio.Task[None] | None = None
    guard_simple_worker_task: asyncio.Task[None] | None = None
    guard_judge_retention_task: asyncio.Task[None] | None = None
    guard_review_sampling_task: asyncio.Task[None] | None = None
    guard_glide_study_task: asyncio.Task[None] | None = None
    guard_feedback_retention_task: asyncio.Task[None] | None = None
    guard_feedback_review_worker_task: asyncio.Task[None] | None = None
    guard_feedback_review_retention_task: asyncio.Task[None] | None = None
    digest_worker_task: asyncio.Task[None] | None = None
    daily_stats_worker_task: asyncio.Task[None] | None = None
    snooze_worker_task: asyncio.Task[None] | None = None
    alert_checker_task: asyncio.Task[None] | None = None
    pool_warmup_task: asyncio.Task[None] | None = None
    baileys_event_consumer_task: asyncio.Task[None] | None = None
    baileys_message_consumer_task: asyncio.Task[None] | None = None
    waha_message_consumer_task: asyncio.Task[None] | None = None
    waha_chat_metadata_sync_task: asyncio.Task[None] | None = None
    ops_metrics_task: asyncio.Task[None] | None = None
    ops_gauge_task: asyncio.Task[None] | None = None

    async def _sample_ops_gauges() -> None:
        """Sample live gauges (inbox backlog, worker state) into ops_metrics.

        Best-effort: sampled every 60s alongside the recorder flush, so
        backlog trends build up over time without fabricating history.
        """
        assert ops_metrics_recorder is not None
        while True:
            try:
                pending, failed, oldest = await repos.waha_event_inbox.backlog_stats()
                ops_metrics_recorder.gauge(
                    "waha.inbox.pending", pending, provider="waha"
                )
                ops_metrics_recorder.gauge("waha.inbox.failed", failed, provider="waha")
                if oldest is not None:
                    ops_metrics_recorder.gauge(
                        "waha.inbox.oldest_age_seconds", oldest, provider="waha"
                    )
                for worker in await repos.waha_workers.list_workers():
                    ops_metrics_recorder.gauge(
                        "waha.worker.pending",
                        worker.pending,
                        provider="waha",
                        worker_id=worker.worker_id,
                    )
                    ops_metrics_recorder.gauge(
                        "waha.worker.active_sessions",
                        worker.active_sessions,
                        provider="waha",
                        worker_id=worker.worker_id,
                    )
            except asyncio.CancelledError:
                raise
            except Exception:
                _logger.exception("ops metrics gauge sampling failed")
            await asyncio.sleep(60)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        nonlocal \
            scheduler_task, \
            analysis_worker_task, \
            guard_worker_task, \
            guard_simple_worker_task, \
            guard_judge_retention_task, \
            guard_review_sampling_task, \
            guard_glide_study_task, \
            guard_feedback_retention_task, \
            guard_feedback_review_worker_task, \
            guard_feedback_review_retention_task, \
            digest_worker_task
        nonlocal daily_stats_worker_task
        nonlocal snooze_worker_task, alert_checker_task
        nonlocal pool_warmup_task, baileys_event_consumer_task
        nonlocal baileys_message_consumer_task
        nonlocal waha_message_consumer_task
        nonlocal waha_chat_metadata_sync_task
        nonlocal ops_metrics_task, ops_gauge_task
        # Startup: recover stale actions and isolated Guard Live Compare runs.
        try:
            recovered_guard_runs = await guard_live_compare.recover_stale_runs()
            if recovered_guard_runs:
                _logger.info(
                    "recovered %d stale Guard Live Compare runs", recovered_guard_runs
                )
        except Exception:
            _logger.exception("Guard Live Compare recovery failed on startup")
        try:
            recovered = await scheduler.recover()
            if recovered:
                _logger.info("recovered %d stale scheduled actions", recovered)
        except Exception:
            _logger.exception("scheduler recovery failed on startup")
        scheduler_task = asyncio.create_task(scheduler.run_loop())
        _logger.info("scheduler loop started")
        if baileys_event_consumer is not None:
            baileys_event_consumer_task = asyncio.create_task(
                baileys_event_consumer.run_loop()
            )
            _logger.info("Baileys event consumer loop started")
        if baileys_message_consumer is not None:
            baileys_message_consumer_task = asyncio.create_task(
                baileys_message_consumer.run_loop()
            )
            _logger.info("Baileys message consumer loop started")
        if waha_message_consumer is not None:
            waha_message_consumer_task = asyncio.create_task(
                waha_message_consumer.run_loop()
            )
            _logger.info("WAHA message consumer loop started")
        if waha_chat_metadata_sync is not None:
            waha_chat_metadata_sync_task = asyncio.create_task(
                waha_chat_metadata_sync.run_loop()
            )
            _logger.info("WAHA chat metadata sync loop started")
        upgrade_monitor_task = (
            asyncio.create_task(upgrade_monitor.run_loop())
            if upgrade_monitor is not None
            else None
        )
        if ops_metrics_recorder is not None:
            ops_metrics_task = asyncio.create_task(ops_metrics_recorder.run())
            ops_gauge_task = asyncio.create_task(_sample_ops_gauges())
            _logger.info("ops metrics recorder started")

        # Start instance pool warm-up in the background (non-blocking).
        # Early users fall to the slow path if the pool isn't warm yet.
        if pool is not None:
            pool_warmup_task = asyncio.create_task(pool.ensure_capacity())
            _logger.info("instance pool warm-up started in background")

        guard_judge_retention_task = asyncio.create_task(
            simple_worker.run_retention_loop()
        )
        _logger.info("Guard judge snapshot retention loop started")

        # Stratified representative review sampling: sweep + LangSmith
        # delivery run only when explicitly enabled — disabled by
        # default, so no sampling rows are written and no external
        # upload happens until the flag is turned on.
        if guard_review_sampling_enabled:
            guard_review_sampling_task = asyncio.create_task(
                guard_review_sampling_service.run_loop()
            )
            if glide_active_enabled:
                guard_glide_study_task = asyncio.create_task(
                    guard_glide_studies.run_loop()
                )
            _logger.info(
                "Guard review sampling loop started (ff_rate=%s)",
                guard_review_sampling_ff_rate,
            )

        # Guard parent feedback retention: runs whenever a valid retention
        # duration is configured — independent of the template-rollout and
        # processing flags — so feedback metadata is purged on schedule
        # even while only delayed callbacks remain processable.
        if guard_feedback_retention_days is not None:
            guard_feedback_retention_task = asyncio.create_task(
                guard_parent_feedback_handler.run_feedback_retention_loop()
            )
            _logger.info("Guard parent feedback retention loop started")

        # Guard parent feedback review delivery: one dedicated worker loop.
        # Retention (expiry + terminal cleanup) runs independently of the
        # delivery flag so stale review jobs are always expired/deleted on
        # schedule — a privacy requirement, not an operational nicety.
        if guard_parent_feedback_review_worker is not None:
            guard_feedback_review_worker_task = asyncio.create_task(
                guard_parent_feedback_review_worker.run_loop()
            )
            _logger.info("Guard parent feedback review worker loop started")
        if guard_feedback_review_retention_days is not None:
            from echo_v2.services.guard_parent_feedback_review_worker import (
                GuardParentFeedbackReviewRetentionSweeper,
            )

            review_retention_sweeper = GuardParentFeedbackReviewRetentionSweeper(
                jobs=repos.guard_parent_feedback_reviews,
                feedback_retention_days=guard_feedback_retention_days or 0,
                review_retention_days=guard_feedback_review_retention_days or 90,
            )
            guard_feedback_review_retention_task = asyncio.create_task(
                review_retention_sweeper.run_loop()
            )
            _logger.info("Guard parent feedback review retention loop started")

        # Start chat analysis worker only if explicitly enabled.
        if chat_analysis_enabled:
            analysis_worker_task = asyncio.create_task(analysis_worker.run_loop())
            _logger.info("chat analysis worker loop started")
        if guard_simple_enabled:
            guard_simple_worker_task = asyncio.create_task(simple_worker.run_loop())
            _logger.info("Baseline B parent-attention worker loop started")
            _logger.info(
                "Guard chat analysis concurrency=%d", guard_analysis_concurrency
            )
        elif guard_shadow_enabled and chat_analysis_enabled:
            guard_worker_task = asyncio.create_task(guard_worker.run_loop())
            _logger.info("Guard shadow analysis worker loop started")

        # Start digest worker only if explicitly enabled.
        if digest_enabled:
            digest_worker_task = asyncio.create_task(digest_worker.run_loop())
            _logger.info("digest worker loop started")

        # Start daily stats worker only if explicitly enabled.
        if daily_stats_enabled:
            daily_stats_worker_task = asyncio.create_task(daily_stats_worker.run_loop())
            _logger.info("daily stats worker loop started")

        # Start alert checker if enabled.
        if alert_checker is not None:
            alert_checker_task = asyncio.create_task(alert_checker.run_loop())
            _logger.info("alert checker loop started")

        yield

        # Shutdown: cancel the loops.
        if upgrade_monitor_task is not None:
            upgrade_monitor_task.cancel()
            try:
                await upgrade_monitor_task
            except asyncio.CancelledError:
                pass
        if baileys_event_consumer_task is not None:
            baileys_event_consumer_task.cancel()
            try:
                await baileys_event_consumer_task
            except asyncio.CancelledError:
                pass
            _logger.info("Baileys event consumer loop stopped")
        if baileys_message_consumer_task is not None:
            baileys_message_consumer_task.cancel()
            try:
                await baileys_message_consumer_task
            except asyncio.CancelledError:
                pass
            _logger.info("Baileys message consumer loop stopped")
        if waha_message_consumer_task is not None:
            waha_message_consumer_task.cancel()
            try:
                await waha_message_consumer_task
            except asyncio.CancelledError:
                pass
            _logger.info("WAHA message consumer loop stopped")
        if waha_chat_metadata_sync_task is not None:
            waha_chat_metadata_sync_task.cancel()
            try:
                await waha_chat_metadata_sync_task
            except asyncio.CancelledError:
                pass
            _logger.info("WAHA chat metadata sync loop stopped")
        if ops_metrics_task is not None:
            ops_metrics_task.cancel()
            try:
                await ops_metrics_task
            except asyncio.CancelledError:
                pass
            try:
                await ops_metrics_recorder.flush() if ops_metrics_recorder else None
            except Exception:
                _logger.exception("final ops metrics flush failed")
            _logger.info("ops metrics recorder stopped")
        if ops_gauge_task is not None:
            ops_gauge_task.cancel()
            try:
                await ops_gauge_task
            except asyncio.CancelledError:
                pass
        if alert_checker_task is not None:
            alert_checker_task.cancel()
            try:
                await alert_checker_task
            except asyncio.CancelledError:
                pass
            _logger.info("alert checker loop stopped")
        if digest_worker_task is not None:
            digest_worker_task.cancel()
            try:
                await digest_worker_task
            except asyncio.CancelledError:
                pass
            _logger.info("digest worker loop stopped")
        if daily_stats_worker_task is not None:
            daily_stats_worker_task.cancel()
            try:
                await daily_stats_worker_task
            except asyncio.CancelledError:
                pass
            _logger.info("daily stats worker loop stopped")
        if guard_simple_worker_task is not None:
            guard_simple_worker_task.cancel()
            try:
                await guard_simple_worker_task
            except asyncio.CancelledError:
                pass
            _logger.info("Baseline B parent-attention worker loop stopped")
        await simple_worker.drain_judge_tasks()
        if guard_judge_retention_task is not None:
            guard_judge_retention_task.cancel()
            try:
                await guard_judge_retention_task
            except asyncio.CancelledError:
                pass
            _logger.info("Guard judge retention loop stopped")
        if guard_glide_study_task is not None:
            guard_glide_study_task.cancel()
            try:
                await guard_glide_study_task
            except asyncio.CancelledError:
                pass
        if guard_review_sampling_task is not None:
            guard_review_sampling_task.cancel()
            try:
                await guard_review_sampling_task
            except asyncio.CancelledError:
                pass
            _logger.info("Guard review sampling loop stopped")
        if guard_feedback_retention_task is not None:
            guard_feedback_retention_task.cancel()
            try:
                await guard_feedback_retention_task
            except asyncio.CancelledError:
                pass
            _logger.info("Guard parent feedback retention loop stopped")
        if guard_feedback_review_worker_task is not None:
            guard_feedback_review_worker_task.cancel()
            try:
                await guard_feedback_review_worker_task
            except asyncio.CancelledError:
                pass
            _logger.info("Guard parent feedback review worker loop stopped")
        if guard_feedback_review_retention_task is not None:
            guard_feedback_review_retention_task.cancel()
            try:
                await guard_feedback_review_retention_task
            except asyncio.CancelledError:
                pass
            _logger.info("Guard parent feedback review retention loop stopped")
        if guard_worker_task is not None:
            guard_worker_task.cancel()
            try:
                await guard_worker_task
            except asyncio.CancelledError:
                pass
            _logger.info("Guard shadow analysis worker loop stopped")
        if analysis_worker_task is not None:
            analysis_worker_task.cancel()
            try:
                await analysis_worker_task
            except asyncio.CancelledError:
                pass
            _logger.info("chat analysis worker loop stopped")
        if scheduler_task is not None:
            scheduler_task.cancel()
            try:
                await scheduler_task
            except asyncio.CancelledError:
                pass
            _logger.info("scheduler loop stopped")
        await guard_live_compare.shutdown()

        # Cancel pool warm-up + close pool (cancels refill task).
        if pool_warmup_task is not None:
            pool_warmup_task.cancel()
            try:
                await pool_warmup_task
            except asyncio.CancelledError:
                pass
            _logger.info("instance pool warm-up stopped")
        if pool is not None:
            await pool.aclose()
            _logger.info("instance pool closed")

        if baileys_client is not None:
            await baileys_client.aclose()

        # Close the shared OpenAI client.
        try:
            await raw_openai_client.close()
        except Exception:
            _logger.exception("error closing OpenAI client")

        # Close the cognitive analyzer's dedicated HTTP client (cognitive
        # modes only; the guardmyteen_ai provider is not SDK-based).
        if cognitive_http_client is not None:
            try:
                await cognitive_http_client.aclose()
            except Exception:
                _logger.exception("error closing cognitive HTTP client")

        # Close the Newsletter V2 runtime's dedicated HTTP client
        # (GUARD_NEWSLETTER_ANALYZER_V2_ENABLED only).
        if newsletter_v2_http_client is not None:
            try:
                await newsletter_v2_http_client.aclose()
            except Exception:
                _logger.exception("error closing newsletter v2 HTTP client")

        # Close the pseudonymization stage's dedicated PLAIN HTTP client
        # (stable mode only; never tracing-wrapped).
        if pseudonymization_http_client is not None:
            try:
                await pseudonymization_http_client.aclose()
            except Exception:
                _logger.exception("error closing pseudonymization HTTP client")

        if google_judge_client is not None:
            try:
                await google_judge_client.aio.aclose()
            except Exception:
                _logger.exception("error closing Google Guard judge client")

        # Close the transcriber if one was built.
        if transcriber is not None:
            try:
                await transcriber.close()
            except Exception:
                _logger.exception("error closing transcriber")

    app = FastAPI(title="Echo v2", version="0.1.0", lifespan=lifespan)

    # Green webhook: receives events from the user's WhatsApp (messages,
    # delivery status, connection state changes). Static URL — the instance
    # is resolved from the payload. Message events are deduped via the
    # messages table; status/state events via provider_webhook_events.
    # State events (ProviderConnectionStateChanged) use the atomic
    # state_webhook_repo (claim + update_status in one transaction).
    green_router = build_green_router(
        connection_repo=repos.connections,
        dispatcher=chat_dispatcher,
        dedup_store=repos.webhooks,
        state_webhook_repo=repos.state_webhooks,
    )
    app.include_router(green_router)

    # 360dialog webhook: receives messages from the Echo Business Bot
    # (user commands, vCards, time replies).
    # Bot command router: explicit command dispatch replacing the
    # pre-handler chain. Wire it with the same services the legacy
    # chain used, plus a flow registry for onboarding/scheduling.
    from echo_v2.bot import BotCommandRouter
    from echo_v2.bot.flow_registry import BotFlowRegistry

    flow_registry = BotFlowRegistry(
        onboarding_service=onboarding_service,
        scheduling_flow=flow_service,
    )
    command_router = BotCommandRouter(
        user_resolver=flow_service._user_resolver,
        command_handlers=feedback_handler,
        onboarding_entry=onboarding_service,
        fallback_handler=flow_service.handle,
        flow_registry=flow_registry,
    )
    dialog360_router = build_dialog360_router(
        flow_service=flow_service,
        webhook_secret=d360_settings.webhook_secret,
        adapter=Dialog360EventAdapter(),
        inbox=repos.bot_inbox,
        onboarding_service=onboarding_service,
        feedback_handler=feedback_handler,
        command_router=command_router,
        guard_parent_feedback_handler=guard_parent_feedback_handler,
    )
    app.include_router(dialog360_router)

    # Waiting-list mini web app: token→cookie exchange + JSON API.
    app.include_router(waiting_list_router)
    app.include_router(guard_parent_alert_router)
    app.include_router(guard_debug_router)
    app.include_router(guard_operations_router)
    app.include_router(guard_analytics_router)
    app.include_router(guard_health_router)
    app.include_router(ops_alert_router)
    app.include_router(waha_router)

    # WAHA agent management: command polling + event reporting
    # (per-worker-token authenticated; independent of the batch loop).
    from echo_v2.app.waha_management_routes import build_waha_management_router

    app.include_router(
        build_waha_management_router(
            workers=repos.waha_workers,
            service=waha_session_service,
        )
    )
    app.include_router(guard_demo_router)

    # Public landing page + waitlist signup.
    from echo_v2.app.landing_routes import build_landing_router
    from echo_v2.services.waitlist_notifier import Dialog360WaitlistNotifier

    notifier: Dialog360WaitlistNotifier | None = None
    if owner_phone:
        notifier = Dialog360WaitlistNotifier(
            bot=d360_client,
            owner_phone=owner_phone,
        )
        _logger.info("waitlist notifier enabled for %s", owner_phone)
    else:
        _logger.warning("ECHO_OWNER_PHONE not set — waitlist notifier disabled")

    landing_router = build_landing_router(
        waitlist_repo=repos.waitlist,
        bot_phone=bot_phone,
        base_url=webhook_base_url,
        notifier=notifier,
    )
    app.include_router(landing_router)

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    return app


# Module-level app for uvicorn: `uvicorn echo_v2.app.main:app`
# Created lazily so importing the module doesn't fail without env vars
# (e.g. during test collection). uvicorn will call create_app() on import.
def _get_app() -> FastAPI:
    return create_app()


app = None

# When uvicorn imports this module, it expects `app` to be a FastAPI instance.
# We create it only if DATABASE_URL is set (production). For local dev without
# a database, use `uvicorn echo_v2.app.main:create_app --factory`.
if os.environ.get("DATABASE_URL"):
    app = create_app()
