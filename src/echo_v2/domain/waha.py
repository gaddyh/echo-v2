"""Domain models for the WAHA batch-agent integration (Phase 1).

The WAHA batch agent runs on each WAHA GOWS VM: it reads messages from the
local GOWS SQLite databases, POSTs them in batches to Echo, and deletes its
local rows only after Echo returns an ACK with a matching
``(session, message_id, sha256)`` triple.

Phase 1 only provides durable ingestion + the worker registry. The raw
Whatsmeow payload (``data``) is preserved verbatim — normalization, Guard
analysis, and media transfer are later phases.

Phase 3 adds session management: the ``waha_sessions`` assignment (one stable
WAHA session name per Echo user, pinned to one registered worker) and the
lifecycle state machine driven by WAHA ``session.status`` webhooks.

Phase 3 revision (agent-based management): Echo never talks to WAHA directly.
The per-VM agent polls ``POST /internal/waha/commands`` for management
commands (create/start/get_qr/get_status), executes them against the local
WAHA REST API on 127.0.0.1:3000, and reports results + lifecycle events +
QR images through ``POST /internal/waha/events``. All cross-boundary traffic
is agent-initiated outbound HTTPS. WAHA is a **receive-only** connector —
Echo never sends WhatsApp messages through it.
"""

from __future__ import annotations

import hashlib
import secrets
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from echo_v2.ports.whatsapp import ConnectionStatus

__all__ = [
    "ClaimedWahaMessage",
    "WahaAllocationError",
    "WahaBatchIngestResult",
    "WahaCommand",
    "WahaCommandAction",
    "WahaCommandStatus",
    "WahaFailureCategory",
    "WahaFailureResolution",
    "WahaInboxMessage",
    "WahaIngestionFailure",
    "WahaLifecycleEffect",
    "WahaMediaPayload",
    "WahaRegistrationResult",
    "WahaSessionAssignment",
    "WahaSessionFailure",
    "WahaSessionStatus",
    "WahaTransitionOutcome",
    "WahaWorkerRegistration",
    "WahaWorkerStatus",
    "classify_waha_failure",
    "effect_for_waha_status",
    "generate_worker_token",
    "hash_worker_token_secret",
    "map_waha_session_status",
    "parse_worker_token",
    "status_for_waha_failure",
]


@dataclass(frozen=True)
class WahaMediaPayload:
    """Media descriptor extracted from a GOWS envelope.

    ``media_key`` / ``file_sha256`` are the base64 strings exactly as they
    appear in the envelope (WhatsApp client-side E2E encryption fields).
    ``media_type`` selects the HKDF info string ("WhatsApp <Type> Keys").
    """

    media_type: str
    kind: str
    url: str
    media_key: str
    file_length: int
    file_sha256: str
    mimetype: str | None = None
    file_name: str | None = None


@dataclass(frozen=True)
class ClaimedWahaMessage:
    """One inbox row claimed for processing by the WAHA consumer.

    ``revision`` fences the completion: if the payload is updated while the
    row is being processed (revision bumped, status reset to pending), the
    processor's completion is rejected and the new revision is re-processed.
    ``attempt_count`` is the row's attempt counter AFTER this claim bumped
    it (1 for a first claim): the consumer uses it to detect the FINAL
    allowed attempt, so an edit whose target never arrives surfaces a
    retry-exhausted diagnostic event instead of failing invisibly.
    """

    message: WahaInboxMessage
    revision: int
    worker_id: str
    attempt_count: int = 1


@dataclass(frozen=True)
class WahaInboxMessage:
    """One message as sent by the batch agent (wire fields, typed).

    ``data`` is the complete JSON serialization of the Whatsmeow
    ``events.Message`` — kept as the exact string the agent sent; Echo never
    re-serializes it (legacy mode). In stable-pseudonymized mode ``data``
    instead carries Echo's SANITIZED GOWS-shaped payload with
    ``content_sha256`` as its digest, while ``sha256`` keeps the agent's
    ORIGINAL transport digest of the raw envelope (ACK verification and
    revision detection are unchanged). ``from_me`` / ``is_real`` keep the
    wire's 0/1 integers.
    """

    session: str
    message_id: str
    chat_jid: str
    whatsapp_timestamp: datetime
    from_me: int
    is_real: int
    data: str
    sha256: str
    seq: int
    agent_first_seen_at: datetime
    batch_id: str
    content_sha256: str | None = None


@dataclass(frozen=True)
class WahaIngestionFailure:
    """One durable sanitized record of a stable-mode held message.

    Keyed by the exact transported triple ``(session, message_id,
    sha256)``: an agent redelivery of the same payload is recognized
    without any model call. ``attempts`` counts model-stage delivery
    attempts for the triple; ``terminal`` marks a record whose attempts
    reached the configured maximum (every later redelivery fast-fails —
    never an infinite retry loop). ``failure_code`` is sanitized — never
    raw content, names or identifiers. Recovery is the documented
    operator procedure: delete the row (or reset ``attempts``) to
    re-enable delivery attempts.
    """

    session: str
    message_id: str
    sha256: str
    failure_code: str
    attempts: int
    terminal: bool
    batch_id: str
    next_retry_at: datetime


@dataclass(frozen=True)
class WahaBatchIngestResult:
    """Classification of one batch after the ingest transaction committed.

    ``inserted`` — new ``(session, message_id)`` rows created.
    ``updated`` — existing rows whose ``sha256`` changed (new revision).
    ``duplicated`` — messages identical to what is already stored (no state
    change). Within-batch repeats of the same key+hash are counted by the
    route on top of this.
    """

    inserted: int
    updated: int
    duplicated: int


@dataclass(frozen=True)
class WahaWorkerRegistration:
    """One registration / heartbeat POST from a WAHA batch agent.

    ``management_protocol`` declares support for the Phase 3 agent-based
    management protocol (command polling + event reporting). ``0`` (the
    default, and the value implied by its absence in older agents) means a
    batch-only agent that must never receive onboarding assignments.

    ``resources`` is the optional agent-reported VM/container/disk telemetry
    object (Operations Center contract, migration 0067). Backward
    compatible: old agents never send it and the registry stores NULL.

    ``delivery`` is the optional agent 1.1 delivery-health object (fleet +
    per-session message-delivery metrics, migration 0097) — an INDEPENDENT
    dimension from the worker ``health`` field, which agent 1.1 derives only
    from local infrastructure (process + WAHA API + session storage), never
    from Echo batch POST outcomes. Old agents never send it and the
    registry stores NULL; Echo renders missing delivery telemetry as
    explicitly unknown, never healthy and never zero.
    """

    worker_id: str
    region: str
    endpoint: str
    max_sessions: int
    active_sessions: int
    version: str
    health: str
    reported_heartbeat: datetime
    pending: int
    management_protocol: int = 0
    resources: dict[str, Any] | None = None
    resources_observed_at: datetime | None = None
    delivery: dict[str, Any] | None = None
    delivery_observed_at: datetime | None = None


@dataclass(frozen=True)
class WahaWorkerStatus:
    """Registry read model: reported state + Echo-derived availability.

    ``available`` combines a fresh Echo-side heartbeat with
    ``health == "ok"``. ``has_capacity`` is deliberately separate: capacity
    eligibility is a placement decision, not part of availability.
    ``delivery`` is the agent 1.1 delivery-health snapshot (NULL for agents
    that do not report it — unknown, not healthy).
    """

    worker_id: str
    region: str
    endpoint: str
    max_sessions: int
    active_sessions: int
    agent_version: str
    health: str
    reported_heartbeat: datetime
    last_seen_at: datetime
    first_registered_at: datetime
    pending: int
    available: bool
    has_capacity: bool
    management_protocol: int = 0
    resources: dict[str, Any] | None = None
    resources_observed_at: datetime | None = None
    delivery: dict[str, Any] | None = None
    delivery_observed_at: datetime | None = None


# --- Phase 3: session management --------------------------------------------


class WahaSessionStatus:
    """Raw WAHA ``session.status`` values (wire constants).

    Kept as plain constants (not an enum) so an unknown value from a newer
    WAHA release never crashes the callback path — unknown statuses are
    logged and ignored.
    """

    STARTING = "STARTING"
    SCAN_QR_CODE = "SCAN_QR_CODE"
    WORKING = "WORKING"
    STOPPED = "STOPPED"
    FAILED = "FAILED"


class WahaLifecycleEffect:
    """Side effect queued by a lifecycle transition.

    Persisting the transition and executing its effect are **separate**
    operations: the effect stays queued (``pending_effect``) until it
    completes, so a failed effect is retried on the next callback even when
    the stored status already matches the incoming one.
    """

    CONFIRM_WORKING = "confirm_working"
    NOTIFY_DISCONNECTED = "notify_disconnected"
    DELIVER_QR = "deliver_qr"


def map_waha_session_status(raw: str | None) -> ConnectionStatus | None:
    """Map a raw WAHA session status to Echo's connection status.

    Returns ``None`` for unknown statuses — callers must ignore them safely
    and never change established connection state because of one.
    """
    if raw == WahaSessionStatus.STARTING:
        return ConnectionStatus.CONNECTING
    if raw == WahaSessionStatus.SCAN_QR_CODE:
        return ConnectionStatus.PAIRING_REQUIRED
    if raw == WahaSessionStatus.WORKING:
        return ConnectionStatus.CONNECTED
    # STOPPED and FAILED both mean "user action required to reconnect" —
    # Echo has no 'stopped' status, and PAIRING_REQUIRED is exactly the
    # existing disconnected-needs-user-action state (the disconnect
    # notification flow keys off it).
    if raw in (WahaSessionStatus.STOPPED, WahaSessionStatus.FAILED):
        return ConnectionStatus.PAIRING_REQUIRED
    return None


def effect_for_waha_status(raw: str | None) -> str | None:
    """The side effect queued when a raw WAHA status is applied (or None)."""
    if raw == WahaSessionStatus.WORKING:
        return WahaLifecycleEffect.CONFIRM_WORKING
    if raw == WahaSessionStatus.SCAN_QR_CODE:
        return WahaLifecycleEffect.DELIVER_QR
    if raw in (WahaSessionStatus.STOPPED, WahaSessionStatus.FAILED):
        return WahaLifecycleEffect.NOTIFY_DISCONNECTED
    return None


class WahaFailureCategory:
    """Canonical WhatsApp session failure categories.

    The mapping from raw whatsmeow events into these categories is
    centralized here (Echo-side; the worker agent only preserves the
    original diagnostic information). Verified against the deployed
    whatsmeow fork @49d95f13bf4a (connectionevents.go):

    - ``SELF_RECOVERABLE`` — GOWS/whatsmeow reconnects automatically
      (EOF, connection reset, stream error 503, keepalive timeouts).
      These never produce a FAILED status at all (STARTING → WORKING
      only), so they never appear as failure records — they surface as
      connecting-state downtime and are escalated only when the
      recovery exceeds the staleness threshold.
    - ``UPGRADE_REQUIRED`` — infrastructure intervention; re-pairing
      cannot help.
    - ``REPAIR_REQUIRED`` — the parent must reconnect WhatsApp
      (verified evidence that the existing session credentials are no
      longer usable).
    - ``OTHER_FAILURE`` — operational investigation; do not silently
      ignore and do not automatically ask the parent to re-pair.
    """

    SELF_RECOVERABLE = "self_recoverable"
    UPGRADE_REQUIRED = "upgrade_required"
    REPAIR_REQUIRED = "repair_required"
    OTHER_FAILURE = "other_failure"


class WahaFailureResolution:
    """How an open failure record stopped being active.

    ``RECOVERED`` — a WORKING transition was observed after the failure
    (successful pairing / reconnect): the only thing that establishes
    actual session recovery. ``SUPERSEDED`` — a newer failure replaced
    the open record; the downtime continued under the new record.
    """

    RECOVERED = "recovered"
    SUPERSEDED = "superseded"


def classify_waha_failure(event_type: str | None) -> str:
    """Map a whatsmeow failure event name to a canonical category.

    ``event_type`` is the ``failure.event`` the agent extracted from the
    WAHA session.status webhook's ``payload.data.reason`` — one of the
    six whatsmeow failure events WAHA 2026.10.1 GOWS maps to FAILED,
    ``""`` when the FAILED status carried no reason (QR timeout, session
    start errors, or a pre-0.7 agent), or an unknown event name from a
    newer deployment. Unknown causes classify as OTHER_FAILURE — never
    assumed to need re-pairing on that evidence alone.
    """
    if event_type == "LoggedOut":
        # reasons 401/403/406 only: whatsmeow deleted the session store
        # — the existing credentials are provably unusable
        return WahaFailureCategory.REPAIR_REQUIRED
    if event_type == "ClientOutdated":
        # connect failure 405: the server rejected this client build
        return WahaFailureCategory.UPGRADE_REQUIRED
    # TemporaryBan (402; credentials intact, Expire reported),
    # ConnectFailure (unmapped codes 400/409/415/418/501),
    # CATRefreshError, StreamReplaced (duplicate connection with the
    # same session keys) and unknown causes
    return WahaFailureCategory.OTHER_FAILURE


def status_for_waha_failure(
    failure: WahaSessionFailure | None, *, ever_connected: bool
) -> str:
    """The canonical connection status for a classified FAILED session.

    Reuses the existing lifecycle vocabulary — no new statuses: only
    REPAIR_REQUIRED (and unknown-cause failures during onboarding, where
    the parent's own QR scan is what resolves them) map to
    ``pairing_required``. UPGRADE_REQUIRED maps to ``blocked`` (the user
    cannot act; the deployment must be upgraded), TemporaryBan to
    ``suspended`` (a temporary restriction that lifts without
    re-pairing), every other OTHER_FAILURE to ``degraded``. An
    unknown-cause failure on an established session (durable connection
    history says it has connected before) is ``degraded`` — never assumed
    to need re-pairing on that evidence alone.
    """
    if failure is None or failure.event_type == "":
        return "pairing_required" if not ever_connected else "degraded"
    if failure.category == WahaFailureCategory.REPAIR_REQUIRED:
        return "pairing_required"
    if failure.category == WahaFailureCategory.UPGRADE_REQUIRED:
        return "blocked"
    if failure.event_type == "TemporaryBan":
        return "suspended"
    return "degraded"


@dataclass(frozen=True)
class WahaSessionFailure:
    """One classified session-failure observation from an agent event.

    Built by the session service (validation + classification +
    notification policy) and persisted by the repository in the same
    transaction as the lifecycle transition. ``notify_disconnected``
    is the resolved parent-notification decision: only REPAIR_REQUIRED
    failures (and unknown-cause failures during onboarding, where the
    parent's own action — scanning the QR — is what resolves them)
    notify; UPGRADE_REQUIRED and OTHER_FAILURE never ask the parent to
    re-pair. The decision is persisted with the record so later
    reconciliations without diagnostics can never override it.
    """

    event_type: str
    category: str
    worker_id: str
    error_code: int | None = None
    expire_seconds: int | None = None
    reason: str | None = None
    notify_disconnected: bool = False


@dataclass(frozen=True)
class WahaSessionAssignment:
    """Echo-owned mapping of one user to one WAHA session on one worker.

    ``session_name`` is generated once at initial allocation and is **stable**
    across subsequent onboarding attempts — retries reconcile against the same
    worker and session; Echo never re-allocates while an outcome is unresolved.
    ``status`` holds the Echo-mapped :class:`ConnectionStatus` value of the
    latest applied lifecycle event; it is persisted independently of the
    ``whatsapp_connections`` row so callbacks arriving before the connection
    record is created are not lost. ``last_qr_image`` holds the latest
    agent-delivered QR short-lived (for on-demand re-send on explicit user
    action); it is cleared on pairing and never logged.
    """

    session_name: str
    user_id: str
    worker_id: str
    status: str
    raw_status: str | None = None
    last_status_at: datetime | None = None
    event_seq: int = 0
    pending_effect: str | None = None
    pending_effect_at: datetime | None = None
    last_qr_hash: str | None = None
    last_qr_image: str | None = None
    qr_updated_at: datetime | None = None
    account_phone: str | None = None
    account_identity_at: datetime | None = None
    chat_metadata_synced_at: datetime | None = None
    last_working_at: datetime | None = None


@dataclass(frozen=True)
class WahaTransitionOutcome:
    """Result of fence-applying one lifecycle event.

    ``applied`` is ``True`` only when the event changed state (newer event
    timestamp or different status) — duplicates and stale events do not
    re-apply. ``pending_effect`` carries the queued side effect either way so
    callers retry unfinished effects regardless of duplication.
    """

    applied: bool
    session_name: str
    status: str
    raw_status: str | None
    previous_status: str | None
    event_seq: int
    event_at: datetime | None
    pending_effect: str | None
    pending_effect_at: datetime | None
    connection_updated: bool


class WahaAllocationError(Exception):
    """No eligible WAHA worker is available for a new session assignment.

    Carries diagnostic counts (structured, no secrets) so the caller can log
    *why* allocation failed: stale heartbeats, unhealthy workers, full
    capacity, or missing management configuration.
    """

    def __init__(
        self,
        reason: str,
        *,
        registered: int = 0,
        healthy: int = 0,
        configured: int = 0,
        with_capacity: int = 0,
    ) -> None:
        self.reason = reason
        self.registered = registered
        self.healthy = healthy
        self.configured = configured
        self.with_capacity = with_capacity
        super().__init__(
            f"no eligible WAHA worker (reason={reason}, registered={registered}, "
            f"healthy={healthy}, configured={configured}, "
            f"with_capacity={with_capacity})"
        )


# --- Phase 3 revision: agent command queue ------------------------------------


class WahaCommandAction:
    """Management operations Echo asks the per-VM agent to execute against
    the local WAHA REST API (127.0.0.1:3000). Echo never connects to WAHA."""

    CREATE_AND_START = "create_and_start"
    START = "start"
    GET_QR = "get_qr"
    GET_STATUS = "get_status"
    GET_CHAT_METADATA = "get_chat_metadata"


class WahaCommandStatus:
    PENDING = "pending"
    CLAIMED = "claimed"
    COMPLETED = "completed"
    FAILED = "failed"


@dataclass(frozen=True)
class WahaCommand:
    """One queued management command, assigned to a specific worker.

    Lifecycle: ``pending`` → (agent claims) ``claimed`` (lease-bounded) →
    ``completed`` / ``failed``. A claimed command whose lease expired becomes
    claimable again (bounded by ``attempts``); completion is idempotent.
    """

    command_id: str
    worker_id: str
    session_name: str
    action: str
    status: str
    attempts: int
    created_at: datetime | None = None
    claimed_at: datetime | None = None
    lease_expires_at: datetime | None = None
    completed_at: datetime | None = None
    last_error: str | None = None


# --- Phase 3 revision: per-worker management tokens -----------------------------

_WORKER_TOKEN_PREFIX = "wt_"


def generate_worker_token(worker_id: str) -> str:
    """Issue a per-worker management token.

    Format ``wt_<worker_id>_<secret>`` — the embedded worker id makes
    verification a direct row lookup plus a constant-time secret compare;
    the secret itself is never stored (only its SHA-256 hash is).
    """
    return f"{_WORKER_TOKEN_PREFIX}{worker_id}_{secrets.token_urlsafe(32)}"


def parse_worker_token(token: str) -> tuple[str, str] | None:
    """Split a worker token into ``(worker_id, secret)`` or ``None``."""
    if not token.startswith(_WORKER_TOKEN_PREFIX):
        return None
    remainder = token[len(_WORKER_TOKEN_PREFIX) :]
    worker_id, separator, secret = remainder.partition("_")
    if not separator or not worker_id or not secret:
        return None
    return worker_id, secret


def hash_worker_token_secret(secret: str) -> bytes:
    """The stored form of a worker token's secret (plaintext never stored)."""
    return hashlib.sha256(secret.encode("utf-8")).digest()


@dataclass(frozen=True)
class WahaRegistrationResult:
    """Outcome of one registration / heartbeat POST.

    ``issued_worker_token`` is set exactly once — on the worker's first
    management-capable registration (``management_protocol >= 1`` with no
    existing token). The plaintext token is never persisted; only its
    SHA-256 hash is stored.
    """

    first: bool
    issued_worker_token: str | None = None
