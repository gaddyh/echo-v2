"""SQLAlchemy ORM models for the Echo v2 Foundation DB.

Four tables — ``users``, ``whatsapp_connections``,
``provider_webhook_events``, ``idempotency_operations`` — backing the three
existing repository protocols plus the user anchor.

Style rules (see plan):
* Plain ``Mapped[...]`` classes. No lazy-loading relationships.
* Foreign keys declared but not eagerly joined.
* Finite states use ``TEXT`` + ``CHECK`` (not PostgreSQL ``ENUM``) so
  evolving the value set later is a migration, not ``ALTER TYPE``.
* ``created_at`` set once by DB default ``now()``; ``updated_at`` set
  explicitly by every repository ``UPDATE`` (no trigger magic).
* The migration DDL is the source of truth for production schema; these
  models exist for repository mapping and test convenience.

ORM objects never escape the persistence layer — repositories translate
between domain dataclasses and these rows.
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    ARRAY,
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy import (
    text as sa_text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import (
    DeclarativeBase,
    Mapped,
    mapped_column,
)
from sqlalchemy.types import (
    TIMESTAMP,
    LargeBinary,
    Uuid,
)

__all__ = [
    "AiUsageEventRow",
    "AlertedIncidentRow",
    "BaileysConnectorEventProcessingRow",
    "Base",
    "BotWebhookEventRow",
    "ChatMuteRow",
    "ChatNotInterestedClickRow",
    "ChatRow",
    "ContactRow",
    "GreenInstancePoolRow",
    "GuardAlertEvaluationRow",
    "GuardAlertRow",
    "GuardAnalysisFeedbackEventRow",
    "GuardAnalysisFeedbackRow",
    "GuardAnalysisResultRow",
    "GuardChatStateRow",
    "GuardEvalJudgmentRow",
    "GuardEvalRunRow",
    "GuardEvalSnapshotRow",
    "GuardExposureAssessmentRow",
    "GuardExposureDeliveryOutcomeRow",
    "GuardExposureDeliveryRow",
    "GuardJudgeEvaluationRow",
    "GuardJudgeReviewEventRow",
    "GuardParentAttentionDeliveryOutcomeRow",
    "GuardParentAttentionDeliveryRow",
    "GuardParentFeedbackEventRow",
    "GuardParentFeedbackRow",
    "GuardReconnectRequestRow",
    "GuardReviewSampleRow",
    "GuardSimpleAssessmentRow",
    "GuardThresholdStateRow",
    "GuardianChildLinkRow",
    "GuardianConsentChallengeRow",
    "GuardianConsentRow",
    "IdempotencyOperationRow",
    "MessageRow",
    "OpsMetricRow",
    "ProviderWebhookEventRow",
    "ScheduledActionRow",
    "UserRow",
    "WahaEventInboxRow",
    "WahaWorkerRow",
    "WaitingForMeActionRow",
    "WaitingForMeActiveRow",
    "WaitingForMeFeedbackRow",
    "WaitingListSessionRow",
    "WhatsAppConnectionRow",
]


class Base(DeclarativeBase):
    """Declarative base for all Echo ORM models."""


# --- users -----------------------------------------------------------------


class UserRow(Base):
    """Echo user / account owner — the anchor for everything else."""

    __tablename__ = "users"

    id: Mapped[str] = mapped_column(
        Uuid, primary_key=True, server_default=text("gen_random_uuid()")
    )
    phone_number: Mapped[str] = mapped_column(Text, unique=True, nullable=False)
    first_name: Mapped[str | None] = mapped_column(Text, nullable=True)
    timezone: Mapped[str | None] = mapped_column(Text, nullable=True)
    locale: Mapped[str | None] = mapped_column(Text, nullable=True)
    account_status: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        server_default="active",
    )
    onboarding_status: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        nullable=False,
        server_default=func.now(),
    )

    __table_args__ = (
        CheckConstraint(
            "account_status IN ('active', 'suspended', 'deleted')",
            name="users_account_status_check",
        ),
        CheckConstraint(
            "onboarding_status IS NULL "
            "OR onboarding_status IN ('pending','failed','active','awaiting_guardian_name')",
            name="users_onboarding_status_check",
        ),
    )


# --- whatsapp_connections --------------------------------------------------


class WhatsAppConnectionRow(Base):
    """A user's connection to their WhatsApp via a provider (Green today)."""

    __tablename__ = "whatsapp_connections"

    id: Mapped[str] = mapped_column(
        Uuid, primary_key=True, server_default=text("gen_random_uuid()")
    )
    user_id: Mapped[str] = mapped_column(
        Uuid,
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    provider: Mapped[str] = mapped_column(Text, nullable=False)
    provider_connection_id: Mapped[str] = mapped_column(Text, nullable=False)
    credentials: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    webhook_token_hash: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    connection_status: Mapped[str] = mapped_column(Text, nullable=False)
    provider_raw_status: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_authenticated_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )
    auth_loss_episode_key: Mapped[str | None] = mapped_column(Text, nullable=True)
    baileys_state_version: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        nullable=False,
        server_default=func.now(),
    )

    __table_args__ = (
        UniqueConstraint(
            "user_id", "provider", name="whatsapp_connections_user_provider_key"
        ),
        UniqueConstraint(
            "provider",
            "provider_connection_id",
            name="whatsapp_connections_provider_id_key",
        ),
        CheckConstraint(
            "connection_status IN ("
            "'provisioning','connecting','pairing_required','connected',"
            "'degraded','blocked','suspended','unknown'"
            ")",
            name="whatsapp_connections_status_check",
        ),
    )


# --- provider_webhook_events -----------------------------------------------


class ProviderWebhookEventRow(Base):
    """Receipt/dedupe metadata for a provider webhook notification.

    No raw provider payloads — provider JSON never escapes the integration
    boundary. ``connection_id`` is NOT NULL: an unknown instance is rejected
    at auth (no matching ``webhook_token_hash``) before reaching the dedup
    store, so every authenticated dedupe record has a connection.
    """

    __tablename__ = "provider_webhook_events"

    event_id: Mapped[str] = mapped_column(Text, primary_key=True)
    provider: Mapped[str] = mapped_column(Text, nullable=False)
    connection_id: Mapped[str] = mapped_column(
        Uuid,
        ForeignKey("whatsapp_connections.id", ondelete="CASCADE"),
        nullable=False,
    )
    event_type: Mapped[str | None] = mapped_column(Text, nullable=True)
    received_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        nullable=False,
        server_default=func.now(),
    )


# --- baileys_connector_event_processing ------------------------------------


class BaileysConnectorEventProcessingRow(Base):
    """Echo-owned claim and side-effect ledger for connector state events."""

    __tablename__ = "baileys_connector_event_processing"

    event_id: Mapped[str] = mapped_column(Text, primary_key=True)
    inbox_id: Mapped[int] = mapped_column(nullable=False, unique=True)
    status: Mapped[str] = mapped_column(Text, nullable=False, server_default="claimed")
    claimed_by: Mapped[str | None] = mapped_column(Text, nullable=True)
    claimed_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )
    attempt_count: Mapped[int] = mapped_column(nullable=False, server_default="0")
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    processed_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )
    notification_state: Mapped[str] = mapped_column(
        Text, nullable=False, server_default="none"
    )
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        CheckConstraint(
            "status IN ('claimed','processed','failed')",
            name="baileys_event_processing_status_check",
        ),
        CheckConstraint(
            "notification_state IN ('none','pending','sent')",
            name="baileys_event_processing_notification_check",
        ),
        Index(
            "ix_baileys_event_processing_claim",
            "status",
            "claimed_at",
        ),
    )


# --- bot_webhook_events -----------------------------------------------------


class BotWebhookEventRow(Base):
    """Persistent inbox for 360dialog (Echo Business Bot) webhook events.

    Unlike ``provider_webhook_events`` (which tracks Green API per-user
    connections), this table has no ``connection_id`` — the bot is a single
    shared channel. The ``status`` column tracks the processing lifecycle so
    a mid-processing crash doesn't turn a provider retry into a lost
    duplicate: failed events can be re-claimed, and stale ``processing``
    entries past the lease timeout are reclaimable.
    """

    __tablename__ = "bot_webhook_events"

    event_id: Mapped[str] = mapped_column(Text, primary_key=True)
    status: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        server_default="processing",
    )
    received_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )
    error: Mapped[str | None] = mapped_column(Text, nullable=True)


class IdempotencyOperationRow(Base):
    """Persistent idempotency record with lease + fencing-token semantics.

    See the plan's "Idempotency concurrency" section: ``reserve()`` atomically
    claims or reclaims an expired lease; every owner write is token-guarded
    (``WHERE owner_token = :my_token AND state = 'IN_PROGRESS'``) so a slow
    prior owner cannot overwrite a new owner's outcome.
    """

    __tablename__ = "idempotency_operations"

    key: Mapped[str] = mapped_column(Text, primary_key=True)
    state: Mapped[str] = mapped_column(Text, nullable=False)
    owner_token: Mapped[str | None] = mapped_column(Uuid, nullable=True)
    lease_expires_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True),
        nullable=True,
    )
    outcome: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    attempts: Mapped[int | None] = mapped_column(nullable=True)
    duration_ms: Mapped[float | None] = mapped_column(nullable=True)
    error_type: Mapped[str | None] = mapped_column(Text, nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        nullable=False,
        server_default=func.now(),
    )

    __table_args__ = (
        CheckConstraint(
            "state IN ('IN_PROGRESS', 'SUCCESS', 'FAILURE', 'INDETERMINATE')",
            name="idempotency_operations_state_check",
        ),
        Index(
            "ix_idempotency_operations_state_lease",
            "state",
            "lease_expires_at",
        ),
    )


# --- scheduled_actions ----------------------------------------------------


class ScheduledActionRow(Base):
    """A persisted future action (roadmap §8.4).

    The scheduler claims due rows via ``FOR UPDATE SKIP LOCKED`` on the
    ``(status, execute_at_utc)`` index, sets ``status='in_progress'`` and
    ``claimed_at=now()``, then executes. Stale ``in_progress`` rows
    (``claimed_at`` older than the lease) are reset to ``pending`` on
    restart via :meth:`ScheduledActionRepository.recover_stale`.
    """

    __tablename__ = "scheduled_actions"

    id: Mapped[str] = mapped_column(Uuid, primary_key=True)
    user_id: Mapped[str] = mapped_column(
        Uuid,
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    type: Mapped[str] = mapped_column(Text, nullable=False)
    execute_at_utc: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        nullable=False,
    )
    timezone: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    executed_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True),
        nullable=True,
    )
    result: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    claimed_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True),
        nullable=True,
    )

    __table_args__ = (
        CheckConstraint(
            "status IN ('pending','in_progress','succeeded','failed',"
            "'cancelled','indeterminate')",
            name="scheduled_actions_status_check",
        ),
        CheckConstraint(
            "type IN ('send_whatsapp_message','send_reminder','send_bot_message')",
            name="scheduled_actions_type_check",
        ),
        Index(
            "ix_scheduled_actions_status_execute_at",
            "status",
            "execute_at_utc",
        ),
    )


# --- contacts --------------------------------------------------------------


class ContactRow(Base):
    """A saved contact for a user — populated from vCards sent to the bot.

    Unique on ``(user_id, phone_number)``: sending the same contact again
    updates the display name. Lookup by ``display_name`` lets the user type
    a name instead of re-sending the vCard.
    """

    __tablename__ = "contacts"

    id: Mapped[str] = mapped_column(
        Uuid, primary_key=True, server_default=text("gen_random_uuid()")
    )
    user_id: Mapped[str] = mapped_column(
        Uuid,
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    display_name: Mapped[str] = mapped_column(Text, nullable=False)
    phone_number: Mapped[str] = mapped_column(Text, nullable=False)
    is_starred: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        server_default=text("false"),
    )
    color_label: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
        server_default=None,
    )
    tags: Mapped[list[str]] = mapped_column(
        ARRAY(Text),
        nullable=False,
        server_default=text("'{}'::text[]"),
    )
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        nullable=False,
        server_default=func.now(),
    )

    __table_args__ = (
        UniqueConstraint(
            "user_id",
            "phone_number",
            name="contacts_user_phone_key",
        ),
        Index(
            "ix_contacts_user_id",
            "user_id",
        ),
        CheckConstraint(
            "color_label IS NULL OR color_label IN ('red','yellow','green','blue','purple')",
            name="contacts_color_label_check",
        ),
    )


# --- messages --------------------------------------------------------------


class MessageRow(Base):
    """An immutable record of a single WhatsApp message.

    Deduplicated by ``(connection_id, provider_message_id)`` — a
    duplicate webhook delivery of the same message is a no-op
    (``INSERT ... ON CONFLICT DO NOTHING``). This is the sole dedup
    mechanism for ``ProviderMessageEvent``; status/state events keep
    using ``provider_webhook_events``.

    ``sender_id`` is ``None`` for now; the Green adapter does not yet
    extract the actual sender in group chats.
    """

    __tablename__ = "messages"

    id: Mapped[str] = mapped_column(
        Uuid, primary_key=True, server_default=text("gen_random_uuid()")
    )
    user_id: Mapped[str] = mapped_column(
        Uuid,
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    connection_id: Mapped[str] = mapped_column(
        Uuid,
        ForeignKey("whatsapp_connections.id", ondelete="CASCADE"),
        nullable=False,
    )
    chat_id: Mapped[str] = mapped_column(Text, nullable=False)
    provider_message_id: Mapped[str] = mapped_column(Text, nullable=False)
    direction: Mapped[str] = mapped_column(Text, nullable=False)
    source: Mapped[str | None] = mapped_column(Text, nullable=True)
    sender_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    sender_name: Mapped[str | None] = mapped_column(Text, nullable=True)
    chat_name: Mapped[str | None] = mapped_column(Text, nullable=True)
    timestamp: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        nullable=False,
    )
    message_type: Mapped[str] = mapped_column(Text, nullable=False)
    text: Mapped[str | None] = mapped_column(Text, nullable=True)
    media_reference: Mapped[str | None] = mapped_column(Text, nullable=True)
    media_download_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    media_mime_type: Mapped[str | None] = mapped_column(Text, nullable=True)
    media_file_name: Mapped[str | None] = mapped_column(Text, nullable=True)
    media_size: Mapped[int | None] = mapped_column(Integer, nullable=True)
    guard_processed_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        nullable=False,
        server_default=func.now(),
    )

    __table_args__ = (
        UniqueConstraint(
            "connection_id",
            "provider_message_id",
            name="messages_connection_provider_key",
        ),
        Index(
            "ix_messages_user_chat_timestamp",
            "user_id",
            "chat_id",
            "timestamp",
        ),
        Index(
            "ix_messages_guard_pending",
            "user_id",
            "chat_id",
            "timestamp",
            postgresql_where=sa_text("guard_processed_at IS NULL"),
        ),
    )


# --- message_enrichments ---------------------------------------------------


class MessageEnrichmentRow(Base):
    """Versioned enrichment state for one immutable message."""

    __tablename__ = "message_enrichments"

    id: Mapped[str] = mapped_column(
        Uuid, primary_key=True, server_default=text("gen_random_uuid()")
    )
    message_id: Mapped[str] = mapped_column(
        Uuid, ForeignKey("messages.id", ondelete="CASCADE"), nullable=False
    )
    enrichment_version: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False, server_default="pending")
    kind: Mapped[str | None] = mapped_column(Text, nullable=True)
    text: Mapped[str | None] = mapped_column(Text, nullable=True)
    model: Mapped[str | None] = mapped_column(Text, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    attempts: Mapped[int] = mapped_column(nullable=False, server_default="0")
    lease_owner: Mapped[str | None] = mapped_column(Text, nullable=True)
    lease_expires_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )
    next_retry_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )
    enriched_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    __table_args__ = (
        UniqueConstraint(
            "message_id",
            "enrichment_version",
            name="message_enrichments_message_version_key",
        ),
        CheckConstraint(
            "status IN ('pending','processing','completed','failed','terminal')",
            name="message_enrichments_status_check",
        ),
        Index("ix_message_enrichments_retry", "status", "next_retry_at"),
        Index("ix_message_enrichments_lease", "status", "lease_expires_at"),
    )


# --- pipeline_events -------------------------------------------------------


class PipelineEventRow(Base):
    """Structured, privacy-safe operational event for a pipeline stage."""

    __tablename__ = "pipeline_events"

    id: Mapped[str] = mapped_column(
        Uuid, primary_key=True, server_default=text("gen_random_uuid()")
    )
    event_name: Mapped[str] = mapped_column(Text, nullable=False)
    pipeline: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False)
    message_id: Mapped[str | None] = mapped_column(Uuid, nullable=True)
    event_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    user_id_hash: Mapped[str | None] = mapped_column(Text, nullable=True)
    chat_id_hash: Mapped[str | None] = mapped_column(Text, nullable=True)
    attempt: Mapped[int | None] = mapped_column(nullable=True)
    duration_ms: Mapped[float | None] = mapped_column(nullable=True)
    error_type: Mapped[str | None] = mapped_column(Text, nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    event_metadata: Mapped[dict[str, Any]] = mapped_column(
        "metadata", JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        Index("ix_pipeline_events_created_at", "created_at"),
        Index("ix_pipeline_events_message_id", "message_id"),
        Index("ix_pipeline_events_pipeline_status", "pipeline", "status"),
    )


# --- chats -----------------------------------------------------------------


class ChatRow(Base):
    """Compact per-chat state that also serves as the analysis queue.

    ``activity_version`` increments when a new message advances the chat
    head. ``next_analysis_at`` is derived from the latest provider message
    timestamp plus the quiet period for both directions. Older out-of-order
    messages do not move the chat head. The worker polls for chats where
    ``next_analysis_at <= now()`` and ``activity_version > last_processed_version``.

    Keyed by ``(user_id, chat_id)`` — sufficient for POC (one Green
    connection per user). ``connection_id`` stays in ``messages`` for
    dedup only.
    """

    __tablename__ = "chats"

    user_id: Mapped[str] = mapped_column(
        Uuid,
        ForeignKey("users.id", ondelete="CASCADE"),
        primary_key=True,
        nullable=False,
    )
    chat_id: Mapped[str] = mapped_column(Text, primary_key=True, nullable=False)
    chat_name: Mapped[str | None] = mapped_column(Text, nullable=True)
    activity_version: Mapped[int] = mapped_column(
        nullable=False, server_default=text("0")
    )
    last_message_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        nullable=False,
    )
    last_direction: Mapped[str] = mapped_column(Text, nullable=False)
    next_analysis_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True),
        nullable=True,
    )
    last_processed_version: Mapped[int] = mapped_column(
        nullable=False, server_default=text("0")
    )
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        nullable=False,
        server_default=func.now(),
    )

    __table_args__ = (
        CheckConstraint(
            "last_direction IN ('inbound', 'outbound')",
            name="chats_last_direction_check",
        ),
        Index(
            "ix_chats_next_analysis_at",
            "next_analysis_at",
        ),
    )


# --- guardian_child_links ---------------------------------------------------


class GuardianChildLinkRow(Base):
    """Manual guardian-to-child activation state for Guard."""

    __tablename__ = "guardian_child_links"

    id: Mapped[str] = mapped_column(
        Uuid, primary_key=True, server_default=text("gen_random_uuid()")
    )
    guardian_user_id: Mapped[str] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    child_user_id: Mapped[str] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    status: Mapped[str] = mapped_column(Text, nullable=False)
    guardian_authorized_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )
    safety_enabled_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        UniqueConstraint(
            "guardian_user_id", "child_user_id", name="guardian_child_links_pair_key"
        ),
        CheckConstraint(
            "status IN ('pending', 'active', 'revoked')",
            name="guardian_child_links_status_check",
        ),
        Index("ix_guardian_child_links_child_status", "child_user_id", "status"),
    )


class GuardReconnectRequestRow(Base):
    __tablename__ = "guard_reconnect_requests"

    id: Mapped[str] = mapped_column(
        Uuid, primary_key=True, server_default=text("gen_random_uuid()")
    )
    child_user_id: Mapped[str] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    guardian_user_id: Mapped[str] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    episode_key: Mapped[str] = mapped_column(Text, nullable=False)
    connection_id: Mapped[str] = mapped_column(
        Uuid, ForeignKey("whatsapp_connections.id", ondelete="CASCADE"), nullable=False
    )
    status: Mapped[str] = mapped_column(
        Text, nullable=False, server_default=text("'open'")
    )
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )
    closed_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )

    __table_args__ = (
        UniqueConstraint(
            "guardian_user_id",
            "child_user_id",
            "episode_key",
            name="guard_reconnect_requests_guardian_child_episode_key",
        ),
        CheckConstraint(
            "status IN ('open', 'closed')", name="guard_reconnect_requests_status_check"
        ),
        Index(
            "ix_guard_reconnect_requests_open_child_episode",
            "child_user_id",
            "episode_key",
        ),
    )


# --- guardian_consents ------------------------------------------------------


class GuardianConsentChallengeRow(Base):
    """Durable, enrollment-specific consent presentations.

    Created and persisted BEFORE the authorization message is sent; the
    unique ``challenge_token`` travels in the WhatsApp button callback so
    an acceptance click binds to exactly this presentation (guardian,
    child, enrollment, and the exact policy/message versions shown).
    """

    __tablename__ = "guardian_consent_challenges"

    id: Mapped[str] = mapped_column(
        Uuid, primary_key=True, server_default=text("gen_random_uuid()")
    )
    challenge_token: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    guardian_user_id: Mapped[str] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    child_user_id: Mapped[str] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    enrollment_id: Mapped[str] = mapped_column(
        Uuid, ForeignKey("guardian_child_links.id", ondelete="CASCADE"), nullable=False
    )
    privacy_policy_version: Mapped[str] = mapped_column(Text, nullable=False)
    privacy_policy_sha256: Mapped[str] = mapped_column(Text, nullable=False)
    consent_message_version: Mapped[str] = mapped_column(Text, nullable=False)
    consent_message_snapshot: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(
        Text, nullable=False, server_default=text("'open'")
    )
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )
    consumed_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )
    consumed_provider_event_id: Mapped[str | None] = mapped_column(Text, nullable=True)

    __table_args__ = (
        CheckConstraint(
            "status IN ('open', 'consumed', 'superseded')",
            name="guardian_consent_challenges_status_check",
        ),
        Index("ix_guardian_consent_challenges_enrollment", "enrollment_id"),
        Index(
            "ix_guardian_consent_challenges_guardian_status",
            "guardian_user_id",
            "status",
        ),
        # At most one OPEN challenge per enrollment — the database-level
        # invariant backing create_challenge's supersede-then-insert.
        Index(
            "uq_guardian_consent_challenges_open_enrollment",
            "enrollment_id",
            unique=True,
            postgresql_where=text("status = 'open'"),
        ),
    )


class GuardianConsentRow(Base):
    """Append-only audit trail of guardian consent acceptances."""

    __tablename__ = "guardian_consents"

    id: Mapped[str] = mapped_column(
        Uuid, primary_key=True, server_default=text("gen_random_uuid()")
    )
    guardian_user_id: Mapped[str] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    child_user_id: Mapped[str] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    consented_at: Mapped[datetime] = mapped_column(TIMESTAMP(timezone=True))
    privacy_policy_version: Mapped[str] = mapped_column(Text, nullable=False)
    privacy_policy_sha256: Mapped[str] = mapped_column(Text, nullable=False)
    consent_message_version: Mapped[str] = mapped_column(Text, nullable=False)
    consent_message_snapshot: Mapped[str] = mapped_column(Text, nullable=False)
    provider_event_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    challenge_token: Mapped[str | None] = mapped_column(
        Text,
        ForeignKey("guardian_consent_challenges.challenge_token", ondelete="SET NULL"),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        Index("ix_guardian_consents_pair", "guardian_user_id", "child_user_id"),
        Index("ix_guardian_consents_challenge_token", "challenge_token"),
        Index(
            "uq_guardian_consents_provider_event_id",
            "provider_event_id",
            unique=True,
            postgresql_where=text("provider_event_id IS NOT NULL"),
        ),
    )


# --- guard_chat_state -------------------------------------------------------


class GuardChatStateRow(Base):
    """Independent Guard analysis queue state."""

    __tablename__ = "guard_chat_state"

    child_user_id: Mapped[str] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    chat_id: Mapped[str] = mapped_column(Text, primary_key=True)
    activity_version: Mapped[int] = mapped_column(
        nullable=False, server_default=text("0")
    )
    last_message_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False
    )
    last_analyzed_version: Mapped[int] = mapped_column(
        nullable=False, server_default=text("0")
    )
    last_decision: Mapped[str] = mapped_column(
        Text, nullable=False, server_default="none"
    )
    last_parent_should_know: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    connection_id: Mapped[str | None] = mapped_column(
        Uuid, ForeignKey("whatsapp_connections.id", ondelete="SET NULL"), nullable=True
    )
    last_analysis_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )
    pending_since: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )
    next_analysis_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )
    next_analysis_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    chat_name: Mapped[str | None] = mapped_column(Text, nullable=True)
    is_group: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        CheckConstraint(
            "last_decision IN ('none', 'watch', 'concerning', 'urgent')",
            name="guard_chat_state_decision_check",
        ),
        Index("ix_guard_chat_state_next_analysis_at", "next_analysis_at"),
    )


# --- guard_analysis_attempts -------------------------------------------------


class GuardAnalysisAttemptRow(Base):
    """Operational lifecycle of one Guard worker attempt."""

    __tablename__ = "guard_analysis_attempts"

    id: Mapped[str] = mapped_column(
        Uuid, primary_key=True, server_default=text("gen_random_uuid()")
    )
    child_user_id: Mapped[str] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    chat_id: Mapped[str] = mapped_column(Text, nullable=False)
    target_version: Mapped[int] = mapped_column(nullable=False)
    scheduled_for: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )
    pending_since: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )
    status: Mapped[str] = mapped_column(Text, nullable=False)
    started_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )
    finished_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )
    result_id: Mapped[str | None] = mapped_column(
        Uuid,
        ForeignKey("guard_analysis_results.id", ondelete="SET NULL"),
        nullable=True,
    )
    model: Mapped[str | None] = mapped_column(Text, nullable=True)
    prompt_version: Mapped[str | None] = mapped_column(Text, nullable=True)
    analyzer_version: Mapped[str | None] = mapped_column(Text, nullable=True)
    error_code: Mapped[str | None] = mapped_column(Text, nullable=True)

    __table_args__ = (
        CheckConstraint(
            "status IN ('started', 'committed', 'stale', 'failed')",
            name="guard_analysis_attempts_status_check",
        ),
        Index(
            "ix_guard_analysis_attempts_child_chat_started",
            "child_user_id",
            "chat_id",
            "started_at",
        ),
    )


# --- guard_analysis_results -----------------------------------------------


class GuardAnalysisResultRow(Base):
    """Immutable Guard observation."""

    __tablename__ = "guard_analysis_results"

    id: Mapped[str] = mapped_column(
        Uuid, primary_key=True, server_default=text("gen_random_uuid()")
    )
    child_user_id: Mapped[str] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    connection_id: Mapped[str] = mapped_column(
        Uuid, ForeignKey("whatsapp_connections.id", ondelete="CASCADE"), nullable=False
    )
    chat_id: Mapped[str] = mapped_column(Text, nullable=False)
    target_version: Mapped[int] = mapped_column(nullable=False)
    signals: Mapped[list[str]] = mapped_column(JSONB, nullable=False)
    categories: Mapped[list[str]] = mapped_column(JSONB, nullable=False)
    confidence: Mapped[float] = mapped_column(nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    evidence_message_ids: Mapped[list[str]] = mapped_column(JSONB, nullable=False)
    decision: Mapped[str] = mapped_column(Text, nullable=False)
    model: Mapped[str] = mapped_column(Text, nullable=False)
    prompt_version: Mapped[str] = mapped_column(Text, nullable=False)
    analyzer_version: Mapped[str] = mapped_column(Text, nullable=False)
    taxonomy_version: Mapped[str] = mapped_column(Text, nullable=False)
    diagnostics: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    schedule_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    pending_since: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )
    scheduled_for: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )
    chat_name: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        UniqueConstraint(
            "child_user_id",
            "chat_id",
            "target_version",
            "analyzer_version",
            name="guard_analysis_results_version_key",
        ),
        CheckConstraint(
            "decision IN ('none', 'watch', 'concerning', 'urgent')",
            name="guard_analysis_results_decision_check",
        ),
        Index(
            "ix_guard_analysis_results_child_chat_created",
            "child_user_id",
            "chat_id",
            "created_at",
        ),
    )


class GuardSimpleAssessmentRow(Base):
    """Immutable Baseline B assessment with separately mutable resolution metadata."""

    __tablename__ = "guard_simple_assessments"

    id: Mapped[str] = mapped_column(
        Uuid, primary_key=True, server_default=text("gen_random_uuid()")
    )
    child_user_id: Mapped[str] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    connection_id: Mapped[str] = mapped_column(
        Uuid, ForeignKey("whatsapp_connections.id", ondelete="CASCADE"), nullable=False
    )
    chat_id: Mapped[str] = mapped_column(Text, nullable=False)
    chat_type: Mapped[str] = mapped_column(Text, nullable=False)
    chat_name: Mapped[str] = mapped_column(Text, nullable=False, server_default="")
    timezone: Mapped[str] = mapped_column(Text, nullable=False)
    window_start: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False
    )
    window_end: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False
    )
    parent_should_know: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    child_role: Mapped[str] = mapped_column(Text, nullable=False)
    category: Mapped[str | None] = mapped_column(Text, nullable=True)
    summary: Mapped[str] = mapped_column(Text, nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    evidence_message_ids: Mapped[list[str]] = mapped_column(JSONB, nullable=False)
    input_message_ids: Mapped[list[str]] = mapped_column(JSONB, nullable=False)
    input_content_hash: Mapped[str | None] = mapped_column(Text, nullable=True)
    model: Mapped[str] = mapped_column(Text, nullable=False)
    prompt_version: Mapped[str] = mapped_column(Text, nullable=False)
    analyzer_version: Mapped[str] = mapped_column(Text, nullable=False)
    truncated: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )
    omitted_message_count: Mapped[int] = mapped_column(
        nullable=False, server_default=text("0")
    )
    identity_verified: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("true")
    )
    identity_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    diagnostics: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )
    first_detected_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )
    last_evidence_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )
    resolved_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )
    resolved_by: Mapped[str | None] = mapped_column(Text, nullable=True)

    __table_args__ = (
        CheckConstraint(
            "child_role IN ('target', 'participant', 'bystander', 'unknown')",
            name="guard_simple_assessments_child_role_check",
        ),
        CheckConstraint(
            "category IS NULL OR category IN ('bullying', 'violence', 'coercion', "
            "'sexual_harm', 'unsafe_contact', 'emotional_distress', "
            "'boundary_violation', 'other')",
            name="guard_simple_assessments_category_check",
        ),
        Index(
            "ix_guard_simple_assessments_child_chat_created",
            "child_user_id",
            "chat_id",
            "created_at",
        ),
        Index("ix_guard_simple_assessments_created_at", "created_at"),
    )


class GuardExposureAssessmentRow(Base):
    """Immutable group-level Exposure Guard shadow assessment."""

    __tablename__ = "guard_exposure_assessments"

    id: Mapped[str] = mapped_column(
        Uuid, primary_key=True, server_default=text("gen_random_uuid()")
    )
    child_user_id: Mapped[str] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    connection_id: Mapped[str] = mapped_column(
        Uuid, ForeignKey("whatsapp_connections.id", ondelete="CASCADE"), nullable=False
    )
    chat_id: Mapped[str] = mapped_column(Text, nullable=False)
    chat_type: Mapped[str] = mapped_column(Text, nullable=False)
    chat_name: Mapped[str] = mapped_column(Text, nullable=False, server_default="")
    timezone: Mapped[str] = mapped_column(Text, nullable=False)
    window_start: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False
    )
    window_end: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False
    )
    target_version: Mapped[int] = mapped_column(nullable=False)
    significant_exposure: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    category: Mapped[str | None] = mapped_column(Text, nullable=True)
    summary: Mapped[str] = mapped_column(Text, nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    evidence_message_ids: Mapped[list[str]] = mapped_column(JSONB, nullable=False)
    input_message_ids: Mapped[list[str]] = mapped_column(JSONB, nullable=False)
    input_content_hash: Mapped[str | None] = mapped_column(Text, nullable=True)
    model: Mapped[str] = mapped_column(Text, nullable=False)
    prompt_version: Mapped[str] = mapped_column(Text, nullable=False)
    analyzer_version: Mapped[str] = mapped_column(Text, nullable=False)
    truncated: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )
    omitted_message_count: Mapped[int] = mapped_column(
        nullable=False, server_default=text("0")
    )
    diagnostics: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        CheckConstraint(
            "category IS NULL OR category IN ('violence', 'bullying', 'sexual_harm', 'coercion')",
            name="guard_exposure_assessments_category_check",
        ),
        Index(
            "ix_guard_exposure_assessments_child_chat_created",
            "child_user_id",
            "chat_id",
            "created_at",
        ),
        Index("ix_guard_exposure_assessments_created_at", "created_at"),
    )


class GuardNewsletterAssessmentRow(Base):
    """Immutable channel-content Newsletter Guard assessment.

    Content-incident contract: no child_role, no identity columns, no
    resolution columns — the newsletter analyzer judges channel-authored
    content only, with no child attribution.
    """

    __tablename__ = "guard_newsletter_assessments"

    id: Mapped[str] = mapped_column(
        Uuid, primary_key=True, server_default=text("gen_random_uuid()")
    )
    child_user_id: Mapped[str] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    connection_id: Mapped[str] = mapped_column(
        Uuid, ForeignKey("whatsapp_connections.id", ondelete="CASCADE"), nullable=False
    )
    chat_id: Mapped[str] = mapped_column(Text, nullable=False)
    chat_type: Mapped[str] = mapped_column(Text, nullable=False)
    chat_name: Mapped[str] = mapped_column(Text, nullable=False, server_default="")
    timezone: Mapped[str] = mapped_column(Text, nullable=False)
    window_start: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False
    )
    window_end: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False
    )
    parent_should_know: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    category: Mapped[str | None] = mapped_column(Text, nullable=True)
    summary: Mapped[str] = mapped_column(Text, nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    evidence_message_ids: Mapped[list[str]] = mapped_column(JSONB, nullable=False)
    input_message_ids: Mapped[list[str]] = mapped_column(JSONB, nullable=False)
    input_content_hash: Mapped[str | None] = mapped_column(Text, nullable=True)
    model: Mapped[str] = mapped_column(Text, nullable=False)
    prompt_version: Mapped[str] = mapped_column(Text, nullable=False)
    analyzer_version: Mapped[str] = mapped_column(Text, nullable=False)
    truncated: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )
    omitted_message_count: Mapped[int] = mapped_column(
        nullable=False, server_default=text("0")
    )
    diagnostics: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )
    first_detected_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )
    last_evidence_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )

    __table_args__ = (
        CheckConstraint(
            "chat_type IN ('channel')",
            name="guard_newsletter_assessments_chat_type_check",
        ),
        CheckConstraint(
            "category IS NULL OR category IN ('sexual_content', 'self_harm', "
            "'dangerous_challenge', 'extreme_violence', 'drug_solicitation', "
            "'gambling', 'scam', 'other')",
            name="guard_newsletter_assessments_category_check",
        ),
        Index(
            "ix_guard_newsletter_assessments_child_chat_created",
            "child_user_id",
            "chat_id",
            "created_at",
        ),
        Index("ix_guard_newsletter_assessments_created_at", "created_at"),
    )


class GuardJudgeEvaluationRow(Base):
    __tablename__ = "guard_judge_evaluations"

    id: Mapped[str] = mapped_column(
        Uuid, primary_key=True, server_default=text("gen_random_uuid()")
    )
    child_user_id: Mapped[str] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    guard_type: Mapped[str] = mapped_column(Text, nullable=False)
    assessment_id: Mapped[str] = mapped_column(Uuid, nullable=False)
    # Situation discriminator for per-situation judge jobs (Cognitive
    # Judge): '' for assessment-level jobs (Security/Exposure/
    # Newsletter). NOT NULL with '' server default so the 5-column
    # unique constraint below is a plain constraint (the deployed
    # worker's ON CONFLICT ON CONSTRAINT arbiter stays valid across a
    # rolling deploy) and legacy dedup semantics are unchanged.
    situation_key: Mapped[str] = mapped_column(Text, nullable=False, server_default="")
    serialized_input: Mapped[str] = mapped_column(Text, nullable=False)
    analyzer_output: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    analyzer_model: Mapped[str] = mapped_column(Text, nullable=False)
    analyzer_prompt_version: Mapped[str] = mapped_column(Text, nullable=False)
    analyzer_version: Mapped[str] = mapped_column(Text, nullable=False)
    analyzer_policy: Mapped[str] = mapped_column(Text, nullable=False)
    context_hash: Mapped[str] = mapped_column(Text, nullable=False)
    judge_prompt_version: Mapped[str] = mapped_column(Text, nullable=False)
    configured_judge_model: Mapped[str] = mapped_column(Text, nullable=False)
    configured_judge_provider: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False)
    attempt_count: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0")
    )
    queue_attempt_count: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0")
    )
    next_attempt_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )
    lease_expires_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )
    lease_token: Mapped[str | None] = mapped_column(Uuid, nullable=True)
    reserved_cost_usd: Mapped[Decimal | None] = mapped_column(
        Numeric(12, 6), nullable=True
    )
    budget_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    judge_result: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    judge_model: Mapped[str | None] = mapped_column(Text, nullable=True)
    judge_provider: Mapped[str | None] = mapped_column(Text, nullable=True)
    judge_run_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    judge_run_start_time: Mapped[str | None] = mapped_column(Text, nullable=True)
    queue_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    latency_ms: Mapped[float | None] = mapped_column(nullable=True)
    prompt_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    completion_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    total_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    estimated_cost_usd: Mapped[Decimal | None] = mapped_column(
        Numeric(12, 6), nullable=True
    )
    price_version: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        CheckConstraint(
            "guard_type IN ('security', 'exposure', 'newsletter', 'cognitive')",
            name="guard_judge_evaluations_guard_type_check",
        ),
        CheckConstraint(
            "status IN ('pending', 'running', 'queue_pending', 'completed', 'failed', 'skipped')",
            name="guard_judge_evaluations_status_check",
        ),
        # 5-column dedup: assessment-level for the legacy guards
        # (situation_key '' for every legacy row), per-situation for
        # Cognitive Judge jobs. A same-named plain unique constraint —
        # not an expression index — so the deployed worker's
        # ON CONFLICT ON CONSTRAINT arbiter survives a rolling deploy.
        UniqueConstraint(
            "child_user_id",
            "guard_type",
            "assessment_id",
            "judge_prompt_version",
            "situation_key",
            name="guard_judge_evaluations_assessment_key",
        ),
        Index("ix_guard_judge_evaluations_due", "status", "next_attempt_at"),
        Index("ix_guard_judge_evaluations_created", "status", "created_at"),
        Index("ix_guard_judge_evaluations_created_at", "created_at"),
        Index("ix_guard_judge_evaluations_budget_date", "budget_date"),
    )


class GuardJudgeReviewEventRow(Base):
    __tablename__ = "guard_judge_review_events"

    id: Mapped[str] = mapped_column(
        Uuid, primary_key=True, server_default=text("gen_random_uuid()")
    )
    evaluation_id: Mapped[str | None] = mapped_column(
        Uuid,
        ForeignKey("guard_judge_evaluations.id", ondelete="CASCADE"),
        nullable=True,
    )
    sample_id: Mapped[str | None] = mapped_column(
        Uuid,
        ForeignKey("guard_review_samples.id", ondelete="CASCADE"),
        nullable=True,
    )
    reviewer_user_id: Mapped[str] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    event_type: Mapped[str] = mapped_column(Text, nullable=False)
    human_verdict: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Explicit human ground truth on human_review events (required for
    # both_incorrect; authoritative over verdict-derived labels). Only
    # human_review events may carry it, as an object with a decision key.
    # representative_review events carry the OPTIONAL auxiliary labels
    # collected during the blind representative review (Security category
    # + child_role, Exposure/Newsletter category) as an object WITHOUT a
    # decision key — the binary decision stays in human_verdict, so the
    # estimator (strictly binary) never reads the auxiliary payload.
    ground_truth: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        CheckConstraint(
            "(event_type = 'snapshot_viewed' AND human_verdict IS NULL) OR "
            "(event_type = 'human_review' AND human_verdict IS NOT NULL AND human_verdict IN "
            "('analyzer_correct', 'judge_correct', 'both_incorrect', "
            "'insufficient_information') AND sample_id IS NULL) OR "
            "(event_type = 'representative_review' AND human_verdict IS NOT NULL AND "
            "human_verdict IN ('true', 'false', 'insufficient_information') AND "
            "sample_id IS NOT NULL AND evaluation_id IS NULL)",
            name="guard_judge_review_events_payload_check",
        ),
        CheckConstraint(
            "(event_type NOT IN ('human_review', 'representative_review') "
            "AND ground_truth IS NULL) OR "
            "(event_type = 'human_review' AND (ground_truth IS NULL OR "
            "(jsonb_typeof(ground_truth) = 'object' AND ground_truth ? 'decision'))) OR "
            "(event_type = 'representative_review' AND (ground_truth IS NULL OR "
            "(jsonb_typeof(ground_truth) = 'object' "
            "AND NOT (ground_truth ? 'decision'))))",
            name="guard_judge_review_events_ground_truth_check",
        ),
        Index(
            "ix_guard_judge_review_events_eval_type_created",
            "evaluation_id",
            "event_type",
            "created_at",
        ),
        Index(
            "ix_guard_judge_review_events_reviewer_created",
            "reviewer_user_id",
            "created_at",
        ),
        Index(
            "ix_guard_judge_review_events_sample_created",
            "sample_id",
            "created_at",
        ),
    )


class GuardReviewSampleRow(Base):
    """Stratified sampling frame for representative Guard human review.

    One row per judged evaluation (eligible or excluded). Selection
    fields (``inclusion_probability``, ``sampling_policy_version``,
    ``status`` among the eligible values) are frozen once set; state
    fields (``exclusion_reason``, stratum decisions) track the currently
    observed matrix classification until then.
    """

    __tablename__ = "guard_review_samples"

    id: Mapped[str] = mapped_column(
        Uuid, primary_key=True, server_default=text("gen_random_uuid()")
    )
    evaluation_id: Mapped[str] = mapped_column(Uuid, nullable=False)
    assessment_id: Mapped[str] = mapped_column(Uuid, nullable=False)
    guard_type: Mapped[str] = mapped_column(Text, nullable=False)
    analyzer_decision: Mapped[str | None] = mapped_column(Text, nullable=True)
    judge_decision: Mapped[str | None] = mapped_column(Text, nullable=True)
    analyzer_model: Mapped[str] = mapped_column(Text, nullable=False)
    analyzer_prompt_version: Mapped[str] = mapped_column(Text, nullable=False)
    analyzer_version: Mapped[str] = mapped_column(Text, nullable=False)
    judge_model: Mapped[str | None] = mapped_column(Text, nullable=True)
    judge_prompt_version: Mapped[str] = mapped_column(Text, nullable=False)
    inclusion_probability: Mapped[Decimal | None] = mapped_column(
        Numeric(6, 5), nullable=True
    )
    sampling_policy_version: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(Text, nullable=False)
    exclusion_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    human_label: Mapped[str | None] = mapped_column(Text, nullable=True)
    reviewer_user_id: Mapped[str | None] = mapped_column(Uuid, nullable=True)
    reviewed_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )
    evaluation_created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False
    )
    # When the sampling DECISION was persisted — distinct from
    # evaluation_created_at (the judged evaluation's creation, which
    # drives population windows and FIFO) and from created_at (the first
    # frame-row persistence, which can predate the decision when a
    # pending judgment is first observed as excluded).
    selection_decided_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        CheckConstraint(
            "guard_type IN ('security', 'exposure', 'newsletter')",
            name="guard_review_samples_guard_type_check",
        ),
        CheckConstraint(
            "analyzer_decision IS NULL OR analyzer_decision IN ('true', 'false')",
            name="guard_review_samples_analyzer_decision_check",
        ),
        CheckConstraint(
            "judge_decision IS NULL OR judge_decision IN ('true', 'false')",
            name="guard_review_samples_judge_decision_check",
        ),
        CheckConstraint(
            "inclusion_probability IS NULL OR "
            "(inclusion_probability >= 0 AND inclusion_probability <= 1)",
            name="guard_review_samples_probability_check",
        ),
        CheckConstraint(
            "status IN ('selected', 'not_selected', 'reviewed', 'expired', 'excluded')",
            name="guard_review_samples_status_check",
        ),
        CheckConstraint(
            "human_label IS NULL OR "
            "human_label IN ('true', 'false', 'insufficient_information')",
            name="guard_review_samples_label_check",
        ),
        CheckConstraint(
            "(status = 'excluded') = (exclusion_reason IS NOT NULL)",
            name="guard_review_samples_exclusion_state_check",
        ),
        CheckConstraint(
            "status <> 'excluded' OR (inclusion_probability IS NULL "
            "AND sampling_policy_version IS NULL AND human_label IS NULL "
            "AND selection_decided_at IS NULL)",
            name="guard_review_samples_excluded_no_selection_check",
        ),
        CheckConstraint(
            "status = 'excluded' OR (inclusion_probability IS NOT NULL "
            "AND sampling_policy_version IS NOT NULL "
            "AND analyzer_decision IS NOT NULL AND judge_decision IS NOT NULL "
            "AND selection_decided_at IS NOT NULL)",
            name="guard_review_samples_eligible_selection_check",
        ),
        CheckConstraint(
            "status NOT IN ('selected', 'not_selected', 'expired') OR "
            "(human_label IS NULL AND reviewer_user_id IS NULL "
            "AND reviewed_at IS NULL)",
            name="guard_review_samples_unreviewed_check",
        ),
        CheckConstraint(
            "(status = 'reviewed') = (human_label IS NOT NULL AND "
            "reviewer_user_id IS NOT NULL AND reviewed_at IS NOT NULL)",
            name="guard_review_samples_reviewed_check",
        ),
        UniqueConstraint(
            "evaluation_id", name="guard_review_samples_evaluation_id_key"
        ),
        Index(
            "ix_guard_review_samples_status_eval_created",
            "status",
            "evaluation_created_at",
        ),
        Index("ix_guard_review_samples_guard_status", "guard_type", "status"),
        Index(
            "ix_guard_review_samples_assessment_created",
            "assessment_id",
            "evaluation_created_at",
        ),
    )


class GuardRegressionCandidateDecisionRow(Base):
    """Approve/reject disposition for an investigation-derived candidate.

    Candidates are derived on read (review events + evaluation snapshots +
    canonical Gold); only the human decision is persisted. Identity is the
    conversation fingerprint AND guard type — labels for different guard
    types never overwrite each other. Approval binds to the effective
    labeling version (a changed version requires re-approval) and snapshots
    the sanitized canonical case so the export works after the evaluation
    snapshot expires. The row is child-account-cascaded: the sanitized
    payload is pseudonymized content, never anonymous data.
    """

    __tablename__ = "guard_regression_candidate_decisions"

    id: Mapped[str] = mapped_column(
        Uuid, primary_key=True, server_default=text("gen_random_uuid()")
    )
    fingerprint: Mapped[str] = mapped_column(Text, nullable=False)
    guard_type: Mapped[str] = mapped_column(Text, nullable=False)
    decision: Mapped[str] = mapped_column(Text, nullable=False)
    labeling_version: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    candidate_case: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    child_user_id: Mapped[str] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    decided_by: Mapped[str] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    decided_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False
    )
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        CheckConstraint(
            "guard_type IN ('security', 'exposure', 'newsletter')",
            name="guard_regression_candidate_decisions_guard_type_check",
        ),
        CheckConstraint(
            "decision IN ('approved', 'rejected')",
            name="guard_regression_candidate_decisions_decision_check",
        ),
        CheckConstraint(
            "(decision = 'approved') = (candidate_case IS NOT NULL)",
            name="guard_regression_candidate_decisions_case_state_check",
        ),
        UniqueConstraint(
            "fingerprint",
            "guard_type",
            name="guard_regression_candidate_decisions_identity_key",
        ),
        Index(
            "ix_guard_regression_candidate_decisions_decision_decided",
            "decision",
            "decided_at",
        ),
    )


class GuardIncidentReviewRow(Base):
    """One operator incident review submission (append-only event).

    Reviews are targeted investigations from the Guard Overview incident
    drill-down — never representative samples: they never enter the review
    sampling queue, the quality estimator or analyzer-judge agreement
    metrics, and they never require a judge evaluation (the sanitized
    conversation snapshot travels with the review). The LATEST event per
    (incident, assessment) pair is the current review; every edit appends
    a new event so the full review history is preserved. ``ground_truth``
    is the resolved effective binary + auxiliary labels in the shared
    regression-candidate shape; ``corrections`` carries the structured
    per-field corrections; the snapshot is read from the stored messages
    of the reviewed assessment's analysis window — never reconstructed
    from the current conversation state.
    """

    __tablename__ = "guard_incident_reviews"

    id: Mapped[str] = mapped_column(
        Uuid, primary_key=True, server_default=text("gen_random_uuid()")
    )
    incident_id: Mapped[str] = mapped_column(
        Text, ForeignKey("alerted_incidents.id", ondelete="CASCADE"), nullable=False
    )
    assessment_id: Mapped[str] = mapped_column(Text, nullable=False)
    reviewer_user_id: Mapped[str] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    guard_type: Mapped[str] = mapped_column(Text, nullable=False)
    verdict: Mapped[str] = mapped_column(Text, nullable=False)
    ground_truth: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    corrections: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    feedback_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    conversation_snapshot: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    analyzer_model: Mapped[str | None] = mapped_column(Text, nullable=True)
    analyzer_version: Mapped[str | None] = mapped_column(Text, nullable=True)
    prompt_version: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        CheckConstraint(
            "guard_type IN ('security', 'exposure', 'newsletter')",
            name="guard_incident_reviews_guard_type_check",
        ),
        CheckConstraint(
            "verdict IN ('correct_alert', 'false_positive', "
            "'correct_alert_needs_improvement')",
            name="guard_incident_reviews_verdict_check",
        ),
        CheckConstraint(
            "jsonb_typeof(ground_truth) = 'object' "
            "AND jsonb_typeof(corrections) = 'object' "
            "AND jsonb_typeof(conversation_snapshot) = 'object'",
            name="guard_incident_reviews_payload_check",
        ),
        Index(
            "ix_guard_incident_reviews_incident_assessment_created",
            "incident_id",
            "assessment_id",
            "created_at",
        ),
        Index(
            "ix_guard_incident_reviews_reviewer_created",
            "reviewer_user_id",
            "created_at",
        ),
    )


class GuardParticipantIdentityRow(Base):
    """One permanent participant label in one registry scope (Phase 2A).

    A scope is (monitored child, canonical chat), identified ONLY by
    its domain-separated HMAC fingerprint — the raw chat JID, phone
    numbers, LIDs and participant names are never persisted here, and
    the participant is keyed by a scope-bound HMAC fingerprint (no
    reversible mapping). Labels obey the P identifier contract and are
    never rotated or recycled. Rows cascade with the monitored child's
    account deletion, matching the messages lifecycle. The table is
    written only by the participant identity registry allocation path
    (nothing reads it until Phase 2C wires ingestion).
    """

    __tablename__ = "guard_participant_identities"

    #: Unified identity keys (Phase 2C revision): a row keys a canonical
    #: WhatsApp sender identifier (``sender``), a mention-derived
    #: normalized name (``name``) or a sender's push-name alias
    #: (``alias``); all kinds share the single P-label sequence and one
    #: person's label may carry several keys. The SAME name hash may
    #: map to several labels (``name``/``alias`` rows) — never a merge,
    #: an explicit alternative-identity ambiguity.
    key_kind: Mapped[str] = mapped_column(
        Text, nullable=False, server_default=text("'sender'")
    )

    id: Mapped[str] = mapped_column(
        Uuid, primary_key=True, server_default=text("gen_random_uuid()")
    )
    monitored_child_id: Mapped[str] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    scope_hash: Mapped[str] = mapped_column(Text, nullable=False)
    participant_hash: Mapped[str] = mapped_column(Text, nullable=False)
    participant_label: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        CheckConstraint(
            "participant_label ~ '^P[1-9][0-9]{0,3}$'",
            name="guard_participant_identities_label_check",
        ),
        CheckConstraint(
            "scope_hash ~ '^[0-9a-f]{64}$' AND participant_hash ~ '^[0-9a-f]{64}$'",
            name="guard_participant_identities_fingerprint_check",
        ),
        CheckConstraint(
            "key_kind IN ('sender', 'name', 'alias')",
            name="guard_participant_identities_key_kind_check",
        ),
        Index("ix_guard_participant_identities_child", "monitored_child_id"),
        Index(
            "ix_guard_participant_identities_scope_label",
            "scope_hash",
            "participant_label",
        ),
        Index(
            "uq_guard_participant_identities_sender_key",
            "scope_hash",
            "participant_hash",
            unique=True,
            postgresql_where=text("key_kind = 'sender'"),
        ),
        Index(
            "uq_guard_participant_identities_name_key",
            "scope_hash",
            "participant_hash",
            "participant_label",
            unique=True,
            postgresql_where=text("key_kind IN ('name', 'alias')"),
        ),
    )


class GuardIdentityKeyCheckRow(Base):
    """The single-row HMAC key verification for the identity registry.

    Pins the domain-separated verification fingerprint of
    ``GUARD_IDENTITY_HMAC_SECRET`` (never the secret, never reversible
    to it) so accidental secret changes across restarts and workers
    are detected and allocations are refused instead of silently
    forking the identity namespace. Row ``id`` is always 1 (CHECK
    enforced). A deliberate rotation is an operator procedure that
    includes updating this row — never automatic.
    """

    __tablename__ = "guard_identity_key_checks"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    key_fingerprint: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        CheckConstraint("id = 1", name="guard_identity_key_checks_singleton_check"),
        CheckConstraint(
            "key_fingerprint ~ '^[0-9a-f]{64}$'",
            name="guard_identity_key_checks_fingerprint_check",
        ),
    )


class GuardExternalEntityStateRow(Base):
    """The durable external-entity registry state for one scope (Phase 2B).

    One row per (monitored child, chat) scope, keyed ONLY by the
    domain-separated HMAC scope fingerprint. ``version`` is the
    monotonic compare-and-swap token for staged commits (a concurrent
    commit refuses as stale); ``next_entity_number`` is the protected
    E-label counter; ``runtime_version`` pins the
    identity-pseudonymization runtime the alias fingerprints were
    computed under (a changed runtime refuses loudly instead of
    silently forking the entity namespace). Rows cascade with the
    monitored child's account deletion; nothing reads or writes the
    table until Phase 2C wires ingestion.
    """

    __tablename__ = "guard_external_entity_states"

    scope_hash: Mapped[str] = mapped_column(Text, primary_key=True)
    monitored_child_id: Mapped[str] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    next_entity_number: Mapped[int] = mapped_column(Integer, nullable=False)
    runtime_version: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        CheckConstraint(
            "scope_hash ~ '^[0-9a-f]{64}$'",
            name="guard_external_entity_states_scope_check",
        ),
        CheckConstraint(
            "version >= 0", name="guard_external_entity_states_version_check"
        ),
        CheckConstraint(
            "next_entity_number >= 1",
            name="guard_external_entity_states_counter_check",
        ),
        Index(
            "ix_guard_external_entity_states_child",
            "monitored_child_id",
        ),
    )


class GuardExternalEntityRow(Base):
    """One permanent external-entity alias mapping (Phase 2B).

    The alias fingerprint is the pinned identity-pseudonymization
    runtime's domain-separated HMAC of a normalized name, bound to
    the scope — the only representation persisted (never the original
    name or alias, never reversible). One alias fingerprint maps to
    exactly one label per scope (unique constraint); several aliases
    of ONE person legitimately share a label, so the label column is
    not unique — two people never share a label by construction (the
    counter, the version compare-and-swap and the conflict checks).
    Labels are never rotated or recycled. Rows cascade with the
    monitored child's account deletion, matching the messages
    lifecycle.
    """

    __tablename__ = "guard_external_entities"

    id: Mapped[str] = mapped_column(
        Uuid, primary_key=True, server_default=text("gen_random_uuid()")
    )
    monitored_child_id: Mapped[str] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    scope_hash: Mapped[str] = mapped_column(Text, nullable=False)
    alias_hash: Mapped[str] = mapped_column(Text, nullable=False)
    entity_label: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        UniqueConstraint(
            "scope_hash",
            "alias_hash",
            name="guard_external_entities_scope_alias_key",
        ),
        CheckConstraint(
            "entity_label ~ '^E[1-9][0-9]*$'",
            name="guard_external_entities_label_check",
        ),
        CheckConstraint(
            "scope_hash ~ '^[0-9a-f]{64}$' AND alias_hash ~ '^[0-9a-f]{64}$'",
            name="guard_external_entities_fingerprint_check",
        ),
        Index("ix_guard_external_entities_child", "monitored_child_id"),
    )


class GuardExposureDeliveryRow(Base):
    """Exposure-only delivery state, separate from Security delivery."""

    __tablename__ = "guard_exposure_delivery"

    guardian_user_id: Mapped[str] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    child_user_id: Mapped[str] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    chat_id: Mapped[str] = mapped_column(Text, primary_key=True)
    last_scheduled_assessment_id: Mapped[str | None] = mapped_column(
        Uuid,
        ForeignKey("guard_exposure_assessments.id", ondelete="SET NULL"),
        nullable=True,
    )
    last_scheduled_evidence_ids: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False
    )
    last_action_id: Mapped[str | None] = mapped_column(
        Uuid, ForeignKey("scheduled_actions.id", ondelete="SET NULL"), nullable=True
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )


class GuardExposureDeliveryOutcomeRow(Base):
    """Per-assessment Exposure notification outcome."""

    __tablename__ = "guard_exposure_delivery_outcomes"

    assessment_id: Mapped[str] = mapped_column(
        Uuid,
        ForeignKey("guard_exposure_assessments.id", ondelete="CASCADE"),
        primary_key=True,
    )
    guardian_user_id: Mapped[str] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    child_user_id: Mapped[str] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    chat_id: Mapped[str] = mapped_column(Text, nullable=False)
    evidence_message_ids: Mapped[list[str]] = mapped_column(JSONB, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    scheduled_action_id: Mapped[str | None] = mapped_column(
        Uuid, ForeignKey("scheduled_actions.id", ondelete="SET NULL"), nullable=True
    )
    provider_message_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )
    scheduled_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )
    sent_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )
    failed_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )

    __table_args__ = (
        CheckConstraint(
            "status IN ('not_sent', 'scheduled', 'sent', 'failed', 'indeterminate')",
            name="guard_exposure_delivery_outcome_status_check",
        ),
        Index(
            "ix_guard_exposure_delivery_outcomes_child_chat",
            "child_user_id",
            "chat_id",
        ),
    )


class GuardParentAttentionDeliveryRow(Base):
    """Minimal new-evidence delivery history for Baseline B."""

    __tablename__ = "guard_parent_attention_delivery"

    guardian_user_id: Mapped[str] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    child_user_id: Mapped[str] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    chat_id: Mapped[str] = mapped_column(Text, primary_key=True)
    last_delivered_assessment_id: Mapped[str | None] = mapped_column(
        Uuid,
        ForeignKey("guard_simple_assessments.id", ondelete="SET NULL"),
        nullable=True,
    )
    last_delivered_evidence_ids: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False
    )
    last_scheduled_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )
    last_action_id: Mapped[str | None] = mapped_column(
        Uuid, ForeignKey("scheduled_actions.id", ondelete="SET NULL"), nullable=True
    )
    resolved_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )


class GuardParentAttentionDeliveryOutcomeRow(Base):
    """Per-assessment parent-attention notification outcome."""

    __tablename__ = "guard_parent_attention_delivery_outcomes"

    assessment_id: Mapped[str] = mapped_column(
        Uuid,
        ForeignKey("guard_simple_assessments.id", ondelete="CASCADE"),
        primary_key=True,
    )
    guardian_user_id: Mapped[str] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    child_user_id: Mapped[str] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    chat_id: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    scheduled_action_id: Mapped[str | None] = mapped_column(
        Uuid, ForeignKey("scheduled_actions.id", ondelete="SET NULL"), nullable=True
    )
    provider_message_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )
    scheduled_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )
    sent_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )
    failed_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )

    __table_args__ = (
        CheckConstraint(
            "status IN ('not_sent', 'scheduled', 'sent', 'failed', 'indeterminate')",
            name="guard_parent_attention_delivery_outcome_status_check",
        ),
        Index(
            "ix_guard_parent_attention_delivery_outcomes_status_updated",
            "status",
            "updated_at",
        ),
        Index(
            "ix_guard_parent_attention_delivery_outcomes_child_chat",
            "child_user_id",
            "chat_id",
        ),
    )


class GuardThresholdStateRow(Base):
    """Minimal active threshold state used for Guard episode deduplication."""

    __tablename__ = "guard_threshold_state"

    child_user_id: Mapped[str] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    chat_id: Mapped[str] = mapped_column(Text, primary_key=True)
    threshold_family: Mapped[str] = mapped_column(Text, primary_key=True)
    status: Mapped[str] = mapped_column(Text, nullable=False, server_default="inactive")
    episode_start_version: Mapped[int | None] = mapped_column(nullable=True)
    current_kind: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_processed_version: Mapped[int] = mapped_column(
        nullable=False, server_default=text("0")
    )
    last_supporting_version: Mapped[int | None] = mapped_column(nullable=True)
    last_supporting_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )
    non_actionable_count: Mapped[int] = mapped_column(
        nullable=False, server_default=text("0")
    )
    non_actionable_since: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        CheckConstraint(
            "status IN ('active', 'inactive')",
            name="guard_threshold_state_status_check",
        ),
        CheckConstraint(
            "current_kind IS NULL OR current_kind IN ('notify', 'urgent')",
            name="guard_threshold_state_kind_check",
        ),
    )


# --- guard parent feedback -----------------------------------------------------


class GuardParentFeedbackRow(Base):
    """The effective parent usefulness rating for one notification-recipient.

    Exactly one row per ``(notification_action_id, guardian_user_id)``. The
    ``notification_action_id`` is the durable scheduled-action UUID of the
    Guard notification that carried the feedback buttons. The assessment ID
    is a nullable raw UUID correlation — no FK, so analysis cleanup is never
    blocked and feedback metadata survives assessment deletion. Guardian
    and child FKs cascade on account deletion.
    """

    __tablename__ = "guard_parent_feedback"

    notification_action_id: Mapped[str] = mapped_column(
        Uuid, primary_key=True, autoincrement=False
    )
    guardian_user_id: Mapped[str] = mapped_column(
        Uuid,
        ForeignKey("users.id", ondelete="CASCADE"),
        primary_key=True,
    )
    child_user_id: Mapped[str] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    guard_type: Mapped[str] = mapped_column(Text, nullable=False)
    assessment_id: Mapped[str | None] = mapped_column(Uuid, nullable=True)
    rating: Mapped[str] = mapped_column(Text, nullable=False)
    inbound_message_id: Mapped[str] = mapped_column(Text, nullable=False)
    provider_timestamp: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )
    thank_you_scheduled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        CheckConstraint(
            "rating IN ('helpful', 'not_helpful')",
            name="guard_parent_feedback_rating_check",
        ),
        CheckConstraint(
            "guard_type IN ('security', 'exposure', 'newsletter')",
            name="guard_parent_feedback_guard_type_check",
        ),
        Index(
            "ix_guard_parent_feedback_guardian_created",
            "guardian_user_id",
            "created_at",
        ),
        Index(
            "ix_guard_parent_feedback_child_created",
            "child_user_id",
            "created_at",
        ),
    )


class GuardParentFeedbackEventRow(Base):
    """One immutable inbound feedback response (per WhatsApp message ID).

    Append-only history of every quick-reply click. The effective rating is
    derived by ordering on ``(provider_timestamp, inbound_message_id)`` so a
    webhook retry of an older click can never overwrite a newer answer. The
    unique inbound message ID is the idempotency boundary for duplicate
    webhook deliveries. No FK to the scheduled action — feedback events must
    not block scheduled-action cleanup; the handler resolves the action only
    while it still exists.
    """

    __tablename__ = "guard_parent_feedback_events"

    id: Mapped[str] = mapped_column(
        Uuid, primary_key=True, server_default=text("gen_random_uuid()")
    )
    notification_action_id: Mapped[str] = mapped_column(Uuid, nullable=False)
    guardian_user_id: Mapped[str] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    child_user_id: Mapped[str] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    guard_type: Mapped[str] = mapped_column(Text, nullable=False)
    rating: Mapped[str] = mapped_column(Text, nullable=False)
    inbound_message_id: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    provider_timestamp: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )
    persisted_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        CheckConstraint(
            "rating IN ('helpful', 'not_helpful')",
            name="guard_parent_feedback_events_rating_check",
        ),
        CheckConstraint(
            "guard_type IN ('security', 'exposure', 'newsletter')",
            name="guard_parent_feedback_events_guard_type_check",
        ),
        Index(
            "ix_guard_parent_feedback_events_action",
            "notification_action_id",
        ),
        Index(
            "ix_guard_parent_feedback_events_guardian_persisted",
            "guardian_user_id",
            "persisted_at",
        ),
    )


class GuardParentFeedbackReviewJobRow(Base):
    """Durable delivery job for one negative parent feedback review.

    One row per distinct accepted ``not_helpful`` click — the unique
    ``inbound_message_id`` is the same idempotency boundary as
    ``guard_parent_feedback_events``, so a repeated webhook delivery can
    never create a second review item while distinct negative clicks are
    each tracked individually. Enqueued atomically in the same unit-of-work
    transaction as the feedback event; claimed by the review worker under
    a lease with bounded retries (modeled on ``guard_judge_evaluations``).

    The row carries NO conversation content — the original assessment
    context is recovered by the worker from existing persistence and only
    a sanitized projection is sent to LangSmith. ``assessment_id`` is a
    nullable raw UUID correlation (no FK) so analysis cleanup is never
    blocked; guardian/child FKs cascade on account deletion.
    """

    __tablename__ = "guard_parent_feedback_review_jobs"

    id: Mapped[str] = mapped_column(
        Uuid, primary_key=True, server_default=text("gen_random_uuid()")
    )
    inbound_message_id: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    notification_action_id: Mapped[str] = mapped_column(Uuid, nullable=False)
    guardian_user_id: Mapped[str] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    child_user_id: Mapped[str] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    guard_type: Mapped[str] = mapped_column(Text, nullable=False)
    assessment_id: Mapped[str | None] = mapped_column(Uuid, nullable=True)
    status: Mapped[str] = mapped_column(Text, nullable=False)
    attempt_count: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0")
    )
    queue_attempt_count: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0")
    )
    next_attempt_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )
    lease_expires_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )
    lease_token: Mapped[str | None] = mapped_column(Uuid, nullable=True)
    langsmith_run_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    queue_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    skip_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        CheckConstraint(
            "guard_type IN ('security', 'exposure', 'newsletter')",
            name="guard_parent_feedback_review_jobs_guard_type_check",
        ),
        CheckConstraint(
            "status IN ('pending', 'running', 'queue_pending', 'completed', "
            "'failed', 'skipped', 'expired')",
            name="guard_parent_feedback_review_jobs_status_check",
        ),
        Index(
            "ix_guard_parent_feedback_review_jobs_due",
            "status",
            "next_attempt_at",
        ),
        Index(
            "ix_guard_parent_feedback_review_jobs_created",
            "status",
            "created_at",
        ),
    )


class GuardAlertEvaluationRow(Base):
    """Durable marker that a committed Guard result reached alert policy."""

    __tablename__ = "guard_alert_evaluations"

    analysis_result_id: Mapped[str] = mapped_column(
        Uuid,
        ForeignKey("guard_analysis_results.id", ondelete="CASCADE"),
        primary_key=True,
    )
    guardian_user_id: Mapped[str] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    child_user_id: Mapped[str] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    chat_id: Mapped[str] = mapped_column(Text, nullable=False)
    target_version: Mapped[int] = mapped_column(nullable=False)
    policy_version: Mapped[str] = mapped_column(Text, nullable=False)
    outcome: Mapped[str] = mapped_column(Text, nullable=False)
    evaluated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )
    alert_id: Mapped[str | None] = mapped_column(
        Uuid, ForeignKey("guard_alerts.id", ondelete="SET NULL"), nullable=True
    )

    __table_args__ = (
        CheckConstraint(
            "outcome IN ('scheduled', 'no_action', 'suppressed')",
            name="guard_alert_evaluations_outcome_check",
        ),
        Index(
            "ix_guard_alert_evaluations_child_created", "child_user_id", "evaluated_at"
        ),
    )


class GuardAlertRow(Base):
    """A logical Guard notification event linked to one scheduled action."""

    __tablename__ = "guard_alerts"

    id: Mapped[str] = mapped_column(Uuid, primary_key=True)
    analysis_result_id: Mapped[str] = mapped_column(
        Uuid,
        ForeignKey("guard_analysis_results.id", ondelete="CASCADE"),
        nullable=False,
    )
    guardian_user_id: Mapped[str] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    child_user_id: Mapped[str] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    chat_id: Mapped[str] = mapped_column(Text, nullable=False)
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    categories: Mapped[list[str]] = mapped_column(JSONB, nullable=False)
    summary: Mapped[str] = mapped_column(Text, nullable=False)
    policy_reason: Mapped[str] = mapped_column(Text, nullable=False)
    policy_version: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False)
    scheduled_action_id: Mapped[str] = mapped_column(
        Uuid, ForeignKey("scheduled_actions.id", ondelete="CASCADE"), nullable=False
    )
    logical_event_key: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    threshold_family: Mapped[str] = mapped_column(Text, nullable=False)
    episode_start_version: Mapped[int] = mapped_column(nullable=False)
    detected_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False
    )
    expires_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )
    metadata_json: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)

    __table_args__ = (
        CheckConstraint(
            "kind IN ('notify', 'urgent')",
            name="guard_alerts_kind_check",
        ),
        CheckConstraint(
            "status IN ('scheduled', 'suppressed', 'expired')",
            name="guard_alerts_status_check",
        ),
        Index(
            "ix_guard_alerts_child_chat_created",
            "child_user_id",
            "chat_id",
            "created_at",
        ),
    )


class AlertedIncidentRow(Base):
    """A previously-alerted incident used for semantic deduplication."""

    __tablename__ = "alerted_incidents"

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    child_user_id: Mapped[str] = mapped_column(Text, nullable=False)
    chat_id: Mapped[str] = mapped_column(Text, nullable=False)
    alert_type: Mapped[str] = mapped_column(Text, nullable=False)
    category: Mapped[str | None] = mapped_column(Text, nullable=True)
    summary: Mapped[str] = mapped_column(Text, nullable=False)
    severity_summary: Mapped[str] = mapped_column(Text, nullable=False)
    notified_severity_summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    evidence_message_ids: Mapped[list[str]] = mapped_column(JSONB, nullable=False)
    assessment_ids: Mapped[list[str]] = mapped_column(JSONB, nullable=False)
    last_seen_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False
    )
    closed_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )
    related_incident_id: Mapped[str | None] = mapped_column(
        Text, ForeignKey("alerted_incidents.id"), nullable=True
    )
    notification_version: Mapped[int] = mapped_column(
        nullable=False, server_default=text("1")
    )
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        CheckConstraint(
            "alert_type IN ('security', 'exposure', 'newsletter')",
            name="alerted_incidents_alert_type_check",
        ),
        CheckConstraint(
            "category IS NULL OR category IN ("
            "'bullying', 'violence', 'coercion', 'sexual_harm', 'unsafe_contact', "
            "'emotional_distress', 'boundary_violation', 'sexual_content', "
            "'self_harm', 'dangerous_challenge', 'extreme_violence', "
            "'drug_solicitation', 'gambling', 'scam', 'other')",
            name="alerted_incidents_category_check",
        ),
        Index(
            "idx_alerted_incidents_lookup",
            "child_user_id",
            "chat_id",
            "alert_type",
            "closed_at",
        ),
    )


class GuardAnalysisFeedbackRow(Base):
    __tablename__ = "guard_analysis_feedback"

    result_id: Mapped[str] = mapped_column(
        Uuid,
        ForeignKey("guard_analysis_results.id", ondelete="CASCADE"),
        primary_key=True,
    )
    reviewer_user_id: Mapped[str] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    label: Mapped[str] = mapped_column(Text, nullable=False)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )


class GuardAnalysisFeedbackEventRow(Base):
    __tablename__ = "guard_analysis_feedback_events"

    id: Mapped[str] = mapped_column(
        Uuid, primary_key=True, server_default=text("gen_random_uuid()")
    )
    result_id: Mapped[str] = mapped_column(
        Uuid,
        ForeignKey("guard_analysis_results.id", ondelete="CASCADE"),
        nullable=False,
    )
    reviewer_user_id: Mapped[str] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    old_label: Mapped[str | None] = mapped_column(Text, nullable=True)
    new_label: Mapped[str] = mapped_column(Text, nullable=False)
    old_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    new_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    changed_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        Index("ix_guard_feedback_events_result_changed", "result_id", "changed_at"),
    )


# --- guard_eval --------------------------------------------------------------


class GuardEvalRunRow(Base):
    """Immutable technical metadata for one isolated Live Compare run."""

    __tablename__ = "guard_eval_runs"

    id: Mapped[str] = mapped_column(
        Uuid, primary_key=True, server_default=text("gen_random_uuid()")
    )
    scenario_id: Mapped[str] = mapped_column(Text, nullable=False)
    requester_key: Mapped[str] = mapped_column(Text, nullable=False)
    request_id: Mapped[str] = mapped_column(Text, nullable=False)
    gold_version: Mapped[str] = mapped_column(Text, nullable=False)
    gold_label: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False)
    model: Mapped[str] = mapped_column(Text, nullable=False)
    prompt_version: Mapped[str] = mapped_column(Text, nullable=False)
    analyzer_version: Mapped[str] = mapped_column(Text, nullable=False)
    taxonomy_version: Mapped[str] = mapped_column(Text, nullable=False)
    metadata_json: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )
    started_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )
    completed_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )

    __table_args__ = (
        CheckConstraint(
            "status IN ('running', 'completed', 'failed')",
            name="guard_eval_runs_status_check",
        ),
        UniqueConstraint(
            "requester_key", "request_id", name="guard_eval_runs_request_key"
        ),
        Index("ix_guard_eval_runs_created_at", "created_at"),
        Index("ix_guard_eval_runs_requester_created", "requester_key", "created_at"),
        Index("ix_guard_eval_runs_status_created", "status", "created_at"),
    )


class GuardEvalSnapshotRow(Base):
    """Immutable reproducibility record for one Gold checkpoint."""

    __tablename__ = "guard_eval_snapshots"

    id: Mapped[str] = mapped_column(
        Uuid, primary_key=True, server_default=text("gen_random_uuid()")
    )
    run_id: Mapped[str] = mapped_column(
        Uuid, ForeignKey("guard_eval_runs.id", ondelete="CASCADE"), nullable=False
    )
    scenario_id: Mapped[str] = mapped_column(Text, nullable=False)
    ordinal: Mapped[int] = mapped_column(nullable=False)
    after_message_id: Mapped[str] = mapped_column(Text, nullable=False)
    expected: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    actual: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    diff: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    has_difference: Mapped[bool] = mapped_column(nullable=False)
    failure: Mapped[bool] = mapped_column(nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        UniqueConstraint(
            "run_id", "ordinal", name="guard_eval_snapshots_run_ordinal_key"
        ),
        Index("ix_guard_eval_snapshots_run_ordinal", "run_id", "ordinal"),
    )


class GuardEvalJudgmentRow(Base):
    """Mutable anonymous human interpretation of one immutable snapshot."""

    __tablename__ = "guard_eval_judgments"

    id: Mapped[str] = mapped_column(
        Uuid, primary_key=True, server_default=text("gen_random_uuid()")
    )
    snapshot_id: Mapped[str] = mapped_column(
        Uuid, ForeignKey("guard_eval_snapshots.id", ondelete="CASCADE"), nullable=False
    )
    reviewer_key: Mapped[str] = mapped_column(Text, nullable=False)
    label: Mapped[str] = mapped_column(Text, nullable=False)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        UniqueConstraint(
            "snapshot_id",
            "reviewer_key",
            name="guard_eval_judgments_snapshot_reviewer_key",
        ),
        CheckConstraint(
            "label IN ('accepted_difference', 'real_failure', 'gold_needs_correction', 'undecided')",
            name="guard_eval_judgments_label_check",
        ),
        Index("ix_guard_eval_judgments_snapshot", "snapshot_id"),
    )


# --- waiting_for_me_results -------------------------------------------------


class WaitingForMeResultRow(Base):
    """Immutable record of a single WaitingForMe analysis result.

    One row per analysis run. The worker stores the result here after the
    LLM returns a decision. The ``target_version`` links the result to the
    ``activity_version`` it was computed from — if a new message arrived
    during processing (version changed), the worker discards the result
    and the row is never written.

    Keyed by ``(user_id, chat_id, target_version)`` — one result per
    version per chat. If reprocessed (e.g. after a crash), the same
    version produces a new row with a new ``id`` and ``created_at``.
    """

    __tablename__ = "waiting_for_me_results"

    id: Mapped[str] = mapped_column(
        Uuid, primary_key=True, server_default=text("gen_random_uuid()")
    )
    user_id: Mapped[str] = mapped_column(
        Uuid,
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    chat_id: Mapped[str] = mapped_column(Text, nullable=False)
    target_version: Mapped[int] = mapped_column(nullable=False)
    decision: Mapped[str] = mapped_column(Text, nullable=False)
    next_owner: Mapped[str | None] = mapped_column(Text, nullable=True)
    open_obligation: Mapped[str | None] = mapped_column(Text, nullable=True)
    confidence: Mapped[float | None] = mapped_column(nullable=True)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    conversation_snapshot: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB, nullable=True
    )
    model: Mapped[str | None] = mapped_column(Text, nullable=True)
    prompt_version: Mapped[str | None] = mapped_column(Text, nullable=True)
    analyzer_version: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        nullable=False,
        server_default=func.now(),
    )

    __table_args__ = (
        CheckConstraint(
            "decision IN ('waiting_for_me', 'not_waiting_for_me', 'uncertain')",
            name="wfm_decision_check",
        ),
        Index(
            "ix_wfm_user_chat_created",
            "user_id",
            "chat_id",
            "created_at",
        ),
        UniqueConstraint(
            "user_id",
            "chat_id",
            "target_version",
            name="uq_wfm_results_user_chat_version",
        ),
    )


# --- waiting_for_me_active --------------------------------------------------


class WaitingForMeActiveRow(Base):
    """Current active WaitingForMe state — one row per chat.

    Represents the *current* waiting state of a chat, not history. When a
    new message arrives, ``activity_version`` increments on ``chats`` and
    the active row's ``target_version`` becomes stale (it no longer
    matches ``chats.activity_version``). The worker re-analyzes and
    either:

    - ``WAITING_FOR_ME`` → upsert the active row with the new
      ``target_version`` and ``result_id``, preserving ``waiting_since``
      and ``notified_at``.
    - ``NOT_WAITING_FOR_ME`` / ``UNCERTAIN`` → delete the active row.

    "What's currently waiting" = rows where ``target_version ==
    chats.activity_version``.
    """

    __tablename__ = "waiting_for_me_active"

    id: Mapped[str] = mapped_column(
        Uuid,
        primary_key=True,
        server_default=text("gen_random_uuid()"),
        nullable=False,
    )
    user_id: Mapped[str] = mapped_column(
        Uuid,
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    chat_id: Mapped[str] = mapped_column(Text, nullable=False)
    target_version: Mapped[int] = mapped_column(nullable=False)
    result_id: Mapped[str] = mapped_column(
        Uuid,
        ForeignKey("waiting_for_me_results.id", ondelete="CASCADE"),
        nullable=False,
    )
    waiting_since: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        nullable=False,
    )
    notified_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True),
        nullable=True,
    )
    acknowledged_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True),
        nullable=True,
    )
    snoozed_until: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        nullable=False,
        server_default=func.now(),
    )


# --- waiting_for_me_feedback -------------------------------------------------


class WaitingForMeFeedbackRow(Base):
    """Correctness signal only — was the model's analysis right?

    Stores the user's verdict on a specific analysis result. Does NOT
    mutate active state. Linked to the exact ``result_id`` +
    ``target_version`` the user is judging.

    Verdicts:
    - ``correct`` — Echo was right, the chat was waiting.
    - ``false_positive`` — Echo was wrong, the chat was NOT waiting.
    - ``false_negative`` — Echo missed a waiting chat (reported via פספסתי).
    """

    __tablename__ = "waiting_for_me_feedback"

    id: Mapped[str] = mapped_column(
        Uuid, primary_key=True, server_default=text("gen_random_uuid()")
    )
    user_id: Mapped[str] = mapped_column(
        Uuid,
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    chat_id: Mapped[str] = mapped_column(Text, nullable=False)
    result_id: Mapped[str | None] = mapped_column(
        Uuid,
        ForeignKey("waiting_for_me_results.id", ondelete="SET NULL"),
        nullable=True,
    )
    target_version: Mapped[int | None] = mapped_column(nullable=True)
    verdict: Mapped[str] = mapped_column(Text, nullable=False)
    conversation_snapshot: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB, nullable=True
    )
    provider_message_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    expires_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True),
        nullable=True,
    )

    __table_args__ = (
        CheckConstraint(
            "verdict IN ('correct', 'false_positive', 'false_negative', 'uncertain')",
            name="wfm_feedback_verdict_check",
        ),
        UniqueConstraint(
            "user_id",
            "provider_message_id",
            name="uq_wfm_feedback_message",
        ),
        UniqueConstraint(
            "user_id",
            "result_id",
            name="uq_wfm_feedback_user_result",
        ),
        Index(
            "ix_wfm_feedback_user_chat_created",
            "user_id",
            "chat_id",
            "created_at",
        ),
    )


# --- waiting_for_me_actions --------------------------------------------------


class WaitingForMeActionRow(Base):
    """User actions on active waiting items — what the user asked Echo to do.

    Each row records an action AND its handler mutates current state
    atomically. Idempotent via ``UNIQUE(user_id, provider_message_id)``.

    Action types:
    - ``acknowledge`` — set ``acknowledged_at`` on the active item.
    - ``snooze`` — set ``snoozed_until`` on the active item.
    - ``resolve`` — remove the active item.
    - ``mute_chat`` — upsert ``chat_mutes``.
    - ``unmute_chat`` — remove ``chat_mutes``.
    """

    __tablename__ = "waiting_for_me_actions"

    id: Mapped[str] = mapped_column(
        Uuid, primary_key=True, server_default=text("gen_random_uuid()")
    )
    user_id: Mapped[str] = mapped_column(
        Uuid,
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    chat_id: Mapped[str] = mapped_column(Text, nullable=False)
    active_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    target_version: Mapped[int | None] = mapped_column(nullable=True)
    action_type: Mapped[str] = mapped_column(Text, nullable=False)
    action_payload: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    provider_message_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        nullable=False,
        server_default=func.now(),
    )

    __table_args__ = (
        CheckConstraint(
            "action_type IN ('acknowledge', 'snooze', 'resolve', 'mute_chat', 'unmute_chat')",
            name="wfm_action_type_check",
        ),
        UniqueConstraint(
            "user_id",
            "provider_message_id",
            name="uq_wfm_actions_message",
        ),
        Index(
            "ix_wfm_actions_user_chat_created",
            "user_id",
            "chat_id",
            "created_at",
        ),
    )


# --- chat_mutes --------------------------------------------------------------


class ChatMuteRow(Base):
    """Per-user, per-chat mute record.

    ``permanent = true`` with ``muted_until = NULL`` → muted forever.
    ``permanent = false`` with ``muted_until = <timestamp>`` → temporary mute.
    The CHECK constraint enforces this invariant.
    """

    __tablename__ = "chat_mutes"

    user_id: Mapped[str] = mapped_column(
        Uuid,
        ForeignKey("users.id", ondelete="CASCADE"),
        primary_key=True,
        nullable=False,
    )
    chat_id: Mapped[str] = mapped_column(Text, primary_key=True, nullable=False)
    muted_until: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True),
        nullable=True,
    )
    permanent: Mapped[bool] = mapped_column(
        nullable=False, server_default=text("false")
    )
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        nullable=False,
        server_default=func.now(),
    )

    __table_args__ = (
        CheckConstraint(
            "(permanent = true AND muted_until IS NULL) "
            "OR (permanent = false AND muted_until IS NOT NULL)",
            name="chat_mutes_consistency_check",
        ),
    )


class ChatNotInterestedClickRow(Base):
    """Per-user, per-chat counter for "לא מעניין, שיחכו" clicks.

    Drives the escalating chat snooze (24h → 48h → 1 week → permanent).
    The counter is reset (row deleted) when the user engages with the
    chat via "טופל" / "בוצע".
    """

    __tablename__ = "chat_not_interested_clicks"

    user_id: Mapped[str] = mapped_column(
        Uuid,
        ForeignKey("users.id", ondelete="CASCADE"),
        primary_key=True,
        nullable=False,
    )
    chat_id: Mapped[str] = mapped_column(Text, primary_key=True, nullable=False)
    click_count: Mapped[int] = mapped_column(nullable=False, server_default=text("0"))
    last_click_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )


class DailyDigestRow(Base):
    """One row per user per local_date — tracks whether a digest was sent.

    The UNIQUE(user_id, local_date) constraint provides dedup. If the
    worker crashes after sending but before updating status, the row
    already exists and won't be re-created on the next poll.
    """

    __tablename__ = "daily_digests"

    id: Mapped[str] = mapped_column(
        Uuid, primary_key=True, server_default=text("gen_random_uuid()")
    )
    user_id: Mapped[str] = mapped_column(
        Uuid,
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    local_date: Mapped[date] = mapped_column(nullable=False)
    status: Mapped[str] = mapped_column(
        Text, nullable=False, server_default="processing"
    )
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    sent_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True),
        nullable=True,
    )
    provider_message_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    item_count: Mapped[int] = mapped_column(nullable=False, server_default=text("0"))

    __table_args__ = (
        UniqueConstraint("user_id", "local_date", name="daily_digests_user_date_key"),
        CheckConstraint(
            "status IN ('processing', 'sent', 'empty', 'indeterminate', 'failed')",
            name="daily_digests_status_check",
        ),
        Index("ix_daily_digests_user_date", "user_id", "local_date"),
    )


# --- waiting_list_sessions --------------------------------------------------


class WaitingListSessionRow(Base):
    """One-time URL token session for the waiting-list mini web app.

    The raw token is never stored — only its SHA-256 hash. The token is
    used once (``GET /q/{token}``) to set a Secure HttpOnly cookie, then
    all subsequent API calls use the cookie (``session_id``) for auth.

    Lifecycle:
    * Created by the digest worker when sending the template.
    * ``opened_at`` set on first page open (idempotent).
    * ``last_action_at`` touched on each action.
    * ``revoked_at`` set when the session is revoked.
    * ``expires_at`` — when the session expires (default 48h).
    """

    __tablename__ = "waiting_list_sessions"

    id: Mapped[str] = mapped_column(
        Uuid,
        primary_key=True,
        server_default=text("gen_random_uuid()"),
        nullable=False,
    )
    token_hash: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    user_id: Mapped[str] = mapped_column(
        Uuid,
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    expires_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        nullable=False,
    )
    opened_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True),
        nullable=True,
    )
    last_action_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True),
        nullable=True,
    )
    revoked_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True),
        nullable=True,
    )

    __table_args__ = (
        UniqueConstraint("token_hash", name="uq_wls_token_hash"),
        Index("ix_wls_user_id", "user_id"),
        Index("ix_wls_expires_at", "expires_at"),
    )


# --- waitlist_signups ---------------------------------------------------------


class WaitlistSignupRow(Base):
    """A landing-page waitlist signup with contact and demand signals.

    Not linked to ``users``: signups happen before onboarding. Deduplicated
    by canonical E.164 ``phone_number`` (``INSERT ON CONFLICT DO NOTHING``)
    so repeat submissions are a no-op.
    """

    __tablename__ = "waitlist_signups"

    id: Mapped[str] = mapped_column(
        Uuid,
        primary_key=True,
        server_default=text("gen_random_uuid()"),
        nullable=False,
    )
    name: Mapped[str] = mapped_column(Text, nullable=False)
    phone_number: Mapped[str] = mapped_column(Text, nullable=False)
    willingness_to_pay: Mapped[str | None] = mapped_column(Text, nullable=True)
    preference: Mapped[str | None] = mapped_column(Text, nullable=True)
    children_count: Mapped[str | None] = mapped_column(Text, nullable=True)
    children_ages: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        nullable=False,
        server_default=func.now(),
    )

    __table_args__ = (
        UniqueConstraint("phone_number", name="uq_waitlist_phone"),
        CheckConstraint(
            "willingness_to_pay IN ('free', 'under_30', '30_70', '70_120', '120_plus')",
            name="waitlist_wtp_check",
        ),
        CheckConstraint(
            "preference IN ('android', 'box', 'both')",
            name="waitlist_preference_check",
        ),
    )


# --- green_instance_pool ----------------------------------------------------


class GreenInstancePoolRow(Base):
    """A pre-created Green API instance available for fast onboarding.

    Lifecycle: ``creating`` → ``available`` → ``claimed`` → (deleted by
    ``finalize_claim``). ``failed`` is terminal (cleaned on next
    ``ensure_capacity``, with a best-effort Green ``deleteInstance`` if it
    carries a ``provider_connection_id``).

    Capacity reservation: ``creating`` + ``available`` count toward the
    target size; ``claimed`` does not (it's out of the reserve pool).

    Crash safety:
    * ``provider_connection_id`` / ``api_token`` / ``webhook_token_hash``
      are NULL while ``creating`` (before ``createInstance`` returns). They
      are persisted immediately after ``createInstance`` (via
      ``mark_created``) — *before* the ready poll — so a crash during waiting
      leaves a recoverable row with the Green instance id.
    * ``claimed`` always carries ``claimed_by_user_id`` + ``claimed_at``.
    * ``available`` / ``claimed`` always carry credentials (enforced by
      CHECK constraints).
    """

    __tablename__ = "green_instance_pool"

    id: Mapped[str] = mapped_column(
        Uuid,
        primary_key=True,
        server_default=text("gen_random_uuid()"),
        nullable=False,
    )
    provider_connection_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    api_token: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    webhook_token_hash: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    state: Mapped[str] = mapped_column(Text, nullable=False, server_default="creating")
    claimed_by_user_id: Mapped[str | None] = mapped_column(Uuid, nullable=True)
    claimed_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        nullable=False,
        server_default=func.now(),
    )

    __table_args__ = (
        # A provider_connection_id, when present, is unique across the pool.
        UniqueConstraint(
            "provider_connection_id",
            name="uq_green_pool_provider_id",
        ),
        Index("ix_green_pool_state", "state"),
        CheckConstraint(
            "state IN ('creating', 'available', 'claimed', 'failed')",
            name="green_pool_state_check",
        ),
        # available/claimed/failed-with-id always carry provider_connection_id.
        CheckConstraint(
            "state = 'creating' OR provider_connection_id IS NOT NULL",
            name="green_pool_id_when_not_creating_check",
        ),
        # available/claimed always carry credentials.
        CheckConstraint(
            "state IN ('creating', 'failed') OR api_token IS NOT NULL",
            name="green_pool_credentials_when_ready_check",
        ),
        CheckConstraint(
            "state IN ('creating', 'available', 'failed') "
            "OR webhook_token_hash IS NOT NULL",
            name="green_pool_webhook_hash_when_ready_check",
        ),
        # claimed always carries ownership.
        CheckConstraint(
            "state <> 'claimed' "
            "OR (claimed_by_user_id IS NOT NULL AND claimed_at IS NOT NULL)",
            name="green_pool_claimed_ownership_check",
        ),
    )


# --- ai_usage_events -------------------------------------------------------


class AiUsageEventRow(Base):
    """One billable AI provider call (OpenAI / Gemini / Modal).

    ``invocation_id`` is the idempotency key: a recorder persistence retry
    upserts on conflict, while a genuinely separate billable attempt
    (provider retry, reanalysis, duplicate analysis) gets a fresh
    ``invocation_id`` and its own row. ``logical_ref`` groups related
    attempts for debugging but is not unique.

    See ``echo_v2.domain.ai_usage_event`` for the ``cost_source`` semantics.
    """

    __tablename__ = "ai_usage_events"

    id: Mapped[str] = mapped_column(
        Uuid, primary_key=True, server_default=text("gen_random_uuid()")
    )
    invocation_id: Mapped[str] = mapped_column(Uuid, nullable=False, unique=True)
    logical_ref: Mapped[str | None] = mapped_column(Text, nullable=True)
    cache_group: Mapped[str | None] = mapped_column(Text, nullable=True)
    child_user_id: Mapped[str | None] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), nullable=True
    )
    provider: Mapped[str] = mapped_column(Text, nullable=False)
    operation: Mapped[str] = mapped_column(Text, nullable=False)
    model: Mapped[str] = mapped_column(Text, nullable=False)
    usage_type: Mapped[str] = mapped_column(Text, nullable=False)
    prompt_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    completion_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    cached_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    total_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    usage_details: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    estimated_cost_usd: Mapped[Decimal | None] = mapped_column(
        Numeric(12, 6), nullable=True
    )
    cost_source: Mapped[str] = mapped_column(Text, nullable=False)
    price_version: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(Text, nullable=False)
    provider_request_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    pipeline_event_id: Mapped[str | None] = mapped_column(Uuid, nullable=True)
    error_type: Mapped[str | None] = mapped_column(Text, nullable=True)
    duration_ms: Mapped[float | None] = mapped_column(nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        CheckConstraint(
            "provider IN ('openai', 'google', 'modal')",
            name="ai_usage_events_provider_check",
        ),
        CheckConstraint(
            "usage_type IN ('tokens', 'gpu_seconds', 'audio_seconds', 'image_units')",
            name="ai_usage_events_usage_type_check",
        ),
        CheckConstraint(
            "cost_source IN ('provider_reported', 'measured_usage_priced', "
            "'fallback_estimate', 'unknown')",
            name="ai_usage_events_cost_source_check",
        ),
        CheckConstraint(
            "status IN ('success', 'error')",
            name="ai_usage_events_status_check",
        ),
        Index("ix_ai_usage_events_child_created", "child_user_id", "created_at"),
        Index(
            "ix_ai_usage_events_provider_operation_created",
            "provider",
            "operation",
            "created_at",
        ),
        Index("ix_ai_usage_events_model_created", "model", "created_at"),
        Index("ix_ai_usage_events_created_at", "created_at"),
    )


# --- guard_daily_stats -----------------------------------------------------


class GuardDailyStatsRow(Base):
    """Aggregated daily statistics for one child on one local date."""

    __tablename__ = "guard_daily_stats"

    id: Mapped[str] = mapped_column(
        Uuid, primary_key=True, server_default=text("gen_random_uuid()")
    )
    child_user_id: Mapped[str] = mapped_column(
        Uuid,
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    local_date: Mapped[date] = mapped_column(Date, nullable=False)
    timezone: Mapped[str] = mapped_column(Text, nullable=False)
    # Message counts
    messages_received: Mapped[int] = mapped_column(nullable=False, server_default="0")
    private_messages: Mapped[int] = mapped_column(nullable=False, server_default="0")
    group_messages: Mapped[int] = mapped_column(nullable=False, server_default="0")
    active_private_chats: Mapped[int] = mapped_column(
        nullable=False, server_default="0"
    )
    active_group_chats: Mapped[int] = mapped_column(nullable=False, server_default="0")
    # Media received
    images_received: Mapped[int] = mapped_column(nullable=False, server_default="0")
    videos_received: Mapped[int] = mapped_column(nullable=False, server_default="0")
    audio_received: Mapped[int] = mapped_column(nullable=False, server_default="0")
    links_received: Mapped[int] = mapped_column(nullable=False, server_default="0")
    documents_received: Mapped[int] = mapped_column(nullable=False, server_default="0")
    # Media enriched
    images_enriched: Mapped[int] = mapped_column(nullable=False, server_default="0")
    videos_enriched: Mapped[int] = mapped_column(nullable=False, server_default="0")
    audio_enriched: Mapped[int] = mapped_column(nullable=False, server_default="0")
    links_enriched: Mapped[int] = mapped_column(nullable=False, server_default="0")
    documents_enriched: Mapped[int] = mapped_column(nullable=False, server_default="0")
    # Assessments + detections
    guard_assessments: Mapped[int] = mapped_column(nullable=False, server_default="0")
    security_detections: Mapped[int] = mapped_column(nullable=False, server_default="0")
    exposure_detections: Mapped[int] = mapped_column(nullable=False, server_default="0")
    # Alert delivery
    security_alerts_sent: Mapped[int] = mapped_column(
        nullable=False, server_default="0"
    )
    exposure_alerts_sent: Mapped[int] = mapped_column(
        nullable=False, server_default="0"
    )
    alerts_failed: Mapped[int] = mapped_column(nullable=False, server_default="0")
    # Failures
    analysis_failures: Mapped[int] = mapped_column(nullable=False, server_default="0")
    media_enrichment_failures: Mapped[int] = mapped_column(
        nullable=False, server_default="0"
    )
    # Coverage
    coverage_health: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("true")
    )
    security_attention: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )
    coverage_status: Mapped[str] = mapped_column(
        Text, nullable=False, server_default="protected"
    )
    connection_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        UniqueConstraint(
            "child_user_id",
            "local_date",
            name="guard_daily_stats_child_date_key",
        ),
        CheckConstraint(
            "coverage_status IN ('protected', 'attention', 'incomplete')",
            name="guard_daily_stats_coverage_status_check",
        ),
        Index("ix_guard_daily_stats_local_date", "local_date"),
        Index("ix_guard_daily_stats_coverage_status", "coverage_status"),
    )


class OpsDigestRow(Base):
    """One hourly connector ops digest, ingested via the internal endpoint.

    ``digest_key`` (``worker_id:window_to``) is the idempotency key: the
    connector retries delivery with the same key and must not duplicate.
    ``digest`` holds the LLM output (happened / resolved / still_open);
    ``metrics`` holds the redacted counters that fed it, when provided.
    """

    __tablename__ = "ops_digests"

    id: Mapped[str] = mapped_column(
        Uuid, primary_key=True, server_default=text("gen_random_uuid()")
    )
    digest_key: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    worker_id: Mapped[str] = mapped_column(Text, nullable=False)
    source: Mapped[str] = mapped_column(Text, nullable=False, default="connector")
    severity: Mapped[str] = mapped_column(Text, nullable=False)
    attention: Mapped[bool] = mapped_column(Boolean, nullable=False)
    one_liner: Mapped[str] = mapped_column(Text, nullable=False)
    digest: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    metrics: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    window_from: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )
    window_to: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )
    received_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        Index("ix_ops_digests_received_at", "received_at"),
        Index("ix_ops_digests_worker_id", "worker_id"),
    )


class WahaEventInboxRow(Base):
    """One message durably ingested from a WAHA batch agent.

    ``data`` stores the exact raw Whatsmeow JSON string the agent sent —
    never re-serialized (legacy mode). In stable-pseudonymized mode
    ``data`` instead stores Echo's SANITIZED GOWS-shaped payload (the raw
    envelope never reaches storage) with ``content_sha256`` carrying its
    digest while ``sha256`` keeps the agent's ORIGINAL transport digest
    for exact-triple ACK verification and revision detection.
    ``(session, message_id)`` is the dedup key.
    ``revision`` increments on every payload update and guards processing:
    a processor that handled an older revision can never mark a newer one
    processed. ``from_me`` / ``is_real`` keep the wire's 0/1 integers.
    """

    __tablename__ = "waha_event_inbox"

    id: Mapped[str] = mapped_column(
        Uuid, primary_key=True, server_default=text("gen_random_uuid()")
    )
    session: Mapped[str] = mapped_column(Text, nullable=False)
    message_id: Mapped[str] = mapped_column(Text, nullable=False)
    chat_jid: Mapped[str] = mapped_column(Text, nullable=False)
    whatsapp_timestamp: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False
    )
    from_me: Mapped[int] = mapped_column(Integer, nullable=False)
    is_real: Mapped[int] = mapped_column(Integer, nullable=False)
    data: Mapped[str] = mapped_column(Text, nullable=False)
    sha256: Mapped[str] = mapped_column(Text, nullable=False)
    # Stable-mode only (NULL on legacy rows): the digest of the SANITIZED
    # payload string in ``data`` — deliberately distinct from ``sha256``
    # (the agent's transport digest of the original raw envelope, kept
    # for exact-triple ACK verification and revision detection).
    content_sha256: Mapped[str | None] = mapped_column(Text, nullable=True)
    seq: Mapped[int] = mapped_column(BigInteger, nullable=False)
    agent_first_seen_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False
    )
    first_received_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )
    last_updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )
    status: Mapped[str] = mapped_column(Text, nullable=False, server_default="pending")
    revision: Mapped[int] = mapped_column(Integer, nullable=False, server_default="1")
    batch_id: Mapped[str] = mapped_column(Text, nullable=False)
    attempt_count: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default="0"
    )
    lease_owner: Mapped[str | None] = mapped_column(Text, nullable=True)
    lease_expires_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    claimed_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )
    processed_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )

    __table_args__ = (
        UniqueConstraint(
            "session", "message_id", name="uq_waha_event_inbox_session_message"
        ),
        CheckConstraint("from_me IN (0, 1)", name="ck_waha_event_inbox_from_me"),
        CheckConstraint("is_real IN (0, 1)", name="ck_waha_event_inbox_is_real"),
        CheckConstraint(
            "status IN ('pending', 'processing', 'processed', 'failed')",
            name="ck_waha_event_inbox_status",
        ),
        Index("ix_waha_event_inbox_batch_id", "batch_id"),
        Index(
            "ix_waha_event_inbox_claimable",
            "first_received_at",
            postgresql_where=text("status IN ('pending', 'failed')"),
        ),
        Index(
            "ix_waha_event_inbox_leases",
            "lease_expires_at",
            postgresql_where=text("status = 'processing'"),
        ),
    )


class WahaIngestionFailureRow(Base):
    """One stable-mode message held by a pseudonymization failure.

    The durable, sanitized record that a transported triple
    ``(session, message_id, sha256)`` could NOT be pseudonymized
    (``review_required`` / ``unresolved`` detector outcome or an invalid
    sender identity): the message is never ACKed, nothing raw is
    persisted, and the agent's bounded redelivery is recognized without
    any model call. ``attempts`` bounds total model-stage attempts
    (terminal rows fast-fail every later redelivery); deleting a row —
    the documented recovery procedure — re-enables attempts. Columns
    carry ONLY sanitized failure codes and scheduling: never raw
    envelopes, text, names, JIDs, LIDs or phone numbers.
    """

    __tablename__ = "waha_ingestion_failures"

    id: Mapped[str] = mapped_column(
        Uuid, primary_key=True, server_default=text("gen_random_uuid()")
    )
    session: Mapped[str] = mapped_column(Text, nullable=False)
    message_id: Mapped[str] = mapped_column(Text, nullable=False)
    sha256: Mapped[str] = mapped_column(Text, nullable=False)
    failure_code: Mapped[str] = mapped_column(Text, nullable=False)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, server_default="1")
    terminal: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )
    batch_id: Mapped[str] = mapped_column(Text, nullable=False)
    next_retry_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False
    )
    first_failed_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )
    last_failed_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        UniqueConstraint(
            "session",
            "message_id",
            "sha256",
            name="uq_waha_ingestion_failures_triple",
        ),
        Index(
            "ix_waha_ingestion_failures_retry",
            "terminal",
            "next_retry_at",
        ),
    )


class WahaWorkerRow(Base):
    """One WAHA batch agent registered via POST /internal/waha/register.

    ``last_seen_at`` is Echo's server-side receive time — the authoritative
    heartbeat. ``reported_heartbeat`` is the worker's own clock, kept for
    diagnostics only (clock skew cannot affect availability).
    ``first_registered_at`` is set once and preserved by the upsert.
    """

    __tablename__ = "waha_workers"

    worker_id: Mapped[str] = mapped_column(Text, primary_key=True)
    region: Mapped[str] = mapped_column(Text, nullable=False)
    endpoint: Mapped[str] = mapped_column(Text, nullable=False)
    max_sessions: Mapped[int] = mapped_column(Integer, nullable=False)
    active_sessions: Mapped[int] = mapped_column(Integer, nullable=False)
    agent_version: Mapped[str] = mapped_column(Text, nullable=False)
    health: Mapped[str] = mapped_column(Text, nullable=False)
    reported_heartbeat: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False
    )
    last_seen_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )
    first_registered_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )
    pending: Mapped[int] = mapped_column(Integer, nullable=False)
    management_protocol: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0")
    )
    management_token_hash: Mapped[bytes | None] = mapped_column(
        LargeBinary, nullable=True
    )
    resources: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    resources_observed_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )

    __table_args__ = (
        CheckConstraint(
            "health IN ('starting', 'ok', 'degraded')",
            name="ck_waha_workers_health",
        ),
    )


class WahaSessionRow(Base):
    """One user's WAHA session assignment (Phase 3).

    ``session_name`` is generated once at initial allocation and is stable
    for the life of the assignment; ``worker_id`` pins the registered worker
    that owns the WAHA session. Lifecycle state is persisted independently
    of the ``whatsapp_connections`` row so callbacks can arrive before the
    connection record is created. ``pending_effect`` stays queued until the
    side effect completes — persisting a transition and executing its effect
    are separately retryable.
    """

    __tablename__ = "waha_sessions"

    session_name: Mapped[str] = mapped_column(Text, primary_key=True)
    user_id: Mapped[str] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, unique=True
    )
    worker_id: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False)
    raw_status: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_status_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )
    event_seq: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    pending_effect: Mapped[str | None] = mapped_column(Text, nullable=True)
    pending_effect_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )
    last_qr_hash: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_qr_image: Mapped[str | None] = mapped_column(Text, nullable=True)
    qr_updated_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )
    account_phone: Mapped[str | None] = mapped_column(Text, nullable=True)
    account_identity_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )
    chat_metadata_synced_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )
    last_working_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        CheckConstraint(
            "status IN ("
            "'provisioning','connecting','pairing_required','connected',"
            "'degraded','blocked','suspended','unknown'"
            ")",
            name="ck_waha_sessions_status",
        ),
    )


class WahaCommandRow(Base):
    """One queued WAHA management command (agent-executed, lease-bounded).

    Assigned to a specific worker; the agent claims it by polling, executes
    it against the local WAHA REST API, and reports the result. A claimed
    command whose lease expired becomes claimable again (attempt-capped);
    completion is idempotent.
    """

    __tablename__ = "waha_commands"

    command_id: Mapped[str] = mapped_column(
        Uuid, primary_key=True, server_default=text("gen_random_uuid()")
    )
    worker_id: Mapped[str] = mapped_column(Text, nullable=False)
    session_name: Mapped[str] = mapped_column(Text, nullable=False)
    action: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False, default="pending")
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )
    claimed_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )
    lease_expires_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )
    completed_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)

    __table_args__ = (
        CheckConstraint(
            "action IN ('create_and_start', 'start', 'get_qr', 'get_status',"
            " 'get_chat_metadata')",
            name="ck_waha_commands_action",
        ),
        CheckConstraint(
            "status IN ('pending', 'claimed', 'completed', 'failed')",
            name="ck_waha_commands_status",
        ),
    )


# --- ops_metrics ------------------------------------------------------------


class OpsMetricRow(Base):
    """Time-bucketed, low-cardinality operational counter / gauge.

    One row per (bucket, metric, provider, worker) — never per request and
    never per message: routine polls and heartbeats only bump counters.
    ``value`` is a sampled gauge (last write wins within a bucket),
    ``count``/``sum_ms``/``max_ms`` are cumulative increments within the
    bucket. Written best-effort by the ops metrics recorder; failures are
    logged and never propagated to callers.
    """

    __tablename__ = "ops_metrics"

    bucket_start: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), primary_key=True
    )
    metric: Mapped[str] = mapped_column(Text, primary_key=True)
    provider: Mapped[str] = mapped_column(Text, primary_key=True)
    worker_id: Mapped[str] = mapped_column(Text, primary_key=True)
    value: Mapped[float] = mapped_column(nullable=False, server_default="0")
    count: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default="0")
    sum_ms: Mapped[float | None] = mapped_column(nullable=True)
    max_ms: Mapped[float | None] = mapped_column(nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (Index("ix_ops_metrics_metric_bucket", "metric", "bucket_start"),)


class NewsletterSharedLinkCacheRow(Base):
    """Cross-child shared link-inspection record (eligibility-screened).

    Carries NO child-specific information: keyed by the URL fingerprint
    and the inspection version, success records expire after 7 days and
    failure records after 24 hours; reads treat an expired record as a
    miss. Only public link-inspection results ever land here.
    """

    __tablename__ = "newsletter_shared_link_cache"

    id: Mapped[str] = mapped_column(
        Uuid, primary_key=True, server_default=text("gen_random_uuid()")
    )
    url_fingerprint: Mapped[str] = mapped_column(Text, nullable=False)
    inspection_version: Mapped[str] = mapped_column(Text, nullable=False)
    success: Mapped[bool] = mapped_column(Boolean, nullable=False)
    content_kind: Mapped[str] = mapped_column(
        Text, nullable=False, server_default="unknown"
    )
    destination_domain: Mapped[str | None] = mapped_column(Text, nullable=True)
    resolved_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    extracted: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    media_evidence: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, nullable=False, server_default=text("'[]'::jsonb")
    )
    error_code: Mapped[str | None] = mapped_column(Text, nullable=True)
    fetched_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False
    )
    expires_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        UniqueConstraint(
            "url_fingerprint",
            "inspection_version",
            name="uq_newsletter_link_cache_fingerprint_version",
        ),
        Index("ix_newsletter_link_cache_expires_at", "expires_at"),
    )


class NewsletterPostAssessmentRow(Base):
    """Per-post Newsletter V2 decision and operational state.

    One row per (child, chat, post message): the current notification
    decision (when the post has one), the derived evidence availability
    and the operational state. ``awaiting_evidence`` posts are NOT
    Guard-processed — they stay eligible for reevaluation when missing
    evidence arrives; completed states are never re-analyzed.
    """

    __tablename__ = "newsletter_post_assessments"

    id: Mapped[str] = mapped_column(
        Uuid, primary_key=True, server_default=text("gen_random_uuid()")
    )
    child_user_id: Mapped[str] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    chat_id: Mapped[str] = mapped_column(Text, nullable=False)
    connection_id: Mapped[str] = mapped_column(
        Uuid, ForeignKey("whatsapp_connections.id", ondelete="CASCADE"), nullable=False
    )
    message_id: Mapped[str] = mapped_column(Text, nullable=False)
    post_state: Mapped[str] = mapped_column(Text, nullable=False)
    parent_should_know: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    harm_categories: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, server_default=text("'[]'::jsonb")
    )
    severity: Mapped[str | None] = mapped_column(Text, nullable=True)
    reasoning: Mapped[str | None] = mapped_column(Text, nullable=True)
    evidence_refs: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, server_default=text("'[]'::jsonb")
    )
    evidence_message_ids: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, server_default=text("'[]'::jsonb")
    )
    evidence_status: Mapped[str | None] = mapped_column(Text, nullable=True)
    missing_evidence_refs: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, server_default=text("'[]'::jsonb")
    )
    retry_recommended: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    next_retry_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )
    input_content_hash: Mapped[str | None] = mapped_column(Text, nullable=True)
    analyzer_version: Mapped[str] = mapped_column(
        Text, nullable=False, server_default=""
    )
    prompt_version: Mapped[str] = mapped_column(Text, nullable=False, server_default="")
    model: Mapped[str] = mapped_column(Text, nullable=False, server_default="")
    published_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )
    completed_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )
    error_code: Mapped[str | None] = mapped_column(Text, nullable=True)
    diagnostics: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        UniqueConstraint(
            "child_user_id",
            "chat_id",
            "message_id",
            name="uq_newsletter_posts_child_chat_message",
        ),
        Index(
            "ix_newsletter_posts_awaiting",
            "child_user_id",
            "chat_id",
            postgresql_where=text("post_state = 'awaiting_evidence'"),
        ),
        Index(
            "ix_newsletter_posts_next_retry",
            "child_user_id",
            "chat_id",
            "next_retry_at",
        ),
    )


class NewsletterPostLinkRow(Base):
    """Per-post link inspection state (child-scoped, never shared).

    ``link_index`` is the 1-based order of first appearance of the URL
    in the post's immutable original content — stable across retries,
    restarts and day boundaries.
    """

    __tablename__ = "newsletter_post_links"

    id: Mapped[str] = mapped_column(
        Uuid, primary_key=True, server_default=text("gen_random_uuid()")
    )
    child_user_id: Mapped[str] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    chat_id: Mapped[str] = mapped_column(Text, nullable=False)
    message_id: Mapped[str] = mapped_column(Text, nullable=False)
    link_index: Mapped[int] = mapped_column(Integer, nullable=False)
    url: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False)
    content_kind: Mapped[str] = mapped_column(
        Text, nullable=False, server_default="unknown"
    )
    destination_domain: Mapped[str | None] = mapped_column(Text, nullable=True)
    resolved_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    extracted: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    media_evidence: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, nullable=False, server_default=text("'[]'::jsonb")
    )
    error_code: Mapped[str | None] = mapped_column(Text, nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    next_retry_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )
    cache_hit: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )
    fetched_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        UniqueConstraint(
            "child_user_id",
            "chat_id",
            "message_id",
            "link_index",
            name="uq_newsletter_links_child_chat_message_index",
        ),
        Index(
            "ix_newsletter_links_next_retry",
            "child_user_id",
            "chat_id",
            "next_retry_at",
        ),
    )
