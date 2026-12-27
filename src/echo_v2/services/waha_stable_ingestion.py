"""Stable-pseudonymized WAHA batch ingestion — pseudonymization Phase 2C.

Wires the Phase 2A participant identity registry and the Phase 2B
identity-pseudonymization service into the WAHA batch endpoint, AHEAD
of the first durable database write, when
``GUARD_IDENTITY_MODE=stable_pseudonymized``. Legacy mode (the default)
never constructs this service — byte-identical existing ingestion.

The stable flow per batch (see ``docs/architecture/whatsapp-ingestion.md``
→ "WAHA stable-pseudonymized ingestion (Phase 2C)" for the full contract):

wire batch → auth + SHA-256 verification (unchanged, in the route) →
transport deduplication (already-committed duplicates ACK without any
model call) → failure-record gate (terminally held or backed-off
payloads fast-fail, no model call) → parse the raw GOWS envelopes in
memory (transient — never logged, never persisted) → resolve sessions to
monitored children → split by (monitored child, canonical chat) →
allocate stable P identifiers (Phase 2A, its own transaction BEFORE any
model call — idempotent, so a crash-and-retry maps the same identities
to the same labels) → build the trusted roster from the batch's own
authoritative GOWS sender metadata → load previously pseudonymized
context (byte-identical, never re-transformed) → load external-entity
state → call the Phase 2B service (NO transaction open) → partition
oversized groups into ≤40-message chunks → commit the sanitized inbox
rows and the staged E state in ONE caller-managed transaction per chunk
→ ACK.

Privacy boundary: the original WAHA envelope is NEVER persisted — the
inbox row stores a sanitized GOWS-shaped payload (pseudonymized text,
P-label senders, opaque chat id, media decryption fields only) while
``sha256`` keeps the agent's ORIGINAL transport digest for exact-triple
ACK verification and ``content_sha256`` fingerprints the sanitized
payload. Third-party JIDs/LIDs/phone-shaped tokens inside message text
are replaced with deterministic domain-separated HMAC tokens BEFORE the
model call and in the persisted text. Raw values never reach logs,
exception messages, telemetry or debug dumps.

Failure contract (Phase 2E PARTIAL-PSEUDONYMIZATION policy —
uncertainty about personal names never blocks child safety monitoring):
personal-name uncertainty (ambiguous mentions, coverage gaps, refused
name links, same-name ambiguity) is a PARTIAL outcome — the validated
replacements apply independently, unresolved names stay verbatim, the
messages commit and ACK, and the batch outcome carries aggregate
fully/partially-pseudonymized and unresolved-name-mention counts
(never a raw name). Technical privacy failures, registry integrity
failures, invalid sender identities and malformed envelopes remain
FAIL-CLOSED holds with durable, sanitized failure rows per transported
triple (``waha_ingestion_failures``): redeliveries of the same payload
are recognized without any model call, attempts are bounded with
exponential backoff, and a TERMINAL record whose code is model-unusable
(provider/deadline/mismatch/invalid-plan/structural) routes to the
deterministic-identifier-only FALLBACK — technical identifiers stay
mandatorily redacted, unresolved personal names stay verbatim, no model
output is persisted — while every other terminal code fast-fails until
an operator clears it (the documented recovery procedure).
Environmental failures (unknown session, missing child name, secret
mismatch, database errors) hold WITHOUT a record — the agent's
redelivery re-checks them cheaply, and fixing the environment recovers
the messages immediately.

Model calls never run inside a database transaction. Concurrent work
per chat is fenced by the E-registry version compare-and-swap (a stale
commit reloads and re-runs, bounded) plus an in-process striped
per-scope lock; the database advisory locks in both registries remain
the cross-instance fence. A failure in one chat never blocks unrelated
chats — groups commit independently and the ACK lists exactly the
durably persisted triples.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Any, Protocol, cast
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from echo_v2.domain.ai_usage_event import AiUsageType
from echo_v2.domain.chat import Message
from echo_v2.domain.waha import WahaBatchIngestResult, WahaInboxMessage
from echo_v2.persistence.chat_repositories import (
    PARTICIPANT_LABEL_PATTERN,
    MessageRepository,
)
from echo_v2.persistence.waha_ingestion_failures import (
    WahaIngestionFailureRepository,
)
from echo_v2.ports.whatsapp import MessageDirection
from echo_v2.services.guard_identity_registry import (
    GuardIdentityConcurrentAllocationError,
    GuardIdentityExhaustionError,
    GuardIdentityResolutionError,
    GuardIdentitySecretMismatchError,
    GuardIdentityVerificationMissingError,
    GuardParticipantIdentityRegistry,
    canonicalize_chat_identity,
    canonicalize_participant_identity,
    scope_fingerprint,
)
from echo_v2.services.guard_pseudonymization import (
    MAX_CONTEXT_MESSAGES,
    MAX_NEW_MESSAGES,
    MONITORED_CHILD_SENDER,
    GuardPseudonymizationMessage,
    GuardPseudonymizationRequest,
    GuardPseudonymizationResult,
    GuardPseudonymizationService,
)
from echo_v2.services.reporting.ai_usage_recorder import (
    AiUsageRecorder,
    UsageContext,
    UsagePayload,
    extract_cache_usage,
)
from echo_v2.services.waha_messages import (
    WahaEnvelopeFields,
    parse_envelope_fields,
)
from echo_v2.services.waha_stable_policy import (
    WAHA_STABLE_FALLBACK_ELIGIBLE_CODES,
    GuardDerivedTextPseudonymizationError,
)

__all__ = [
    "DEFAULT_WAHA_STABLE_BACKOFF_SECONDS",
    "DEFAULT_WAHA_STABLE_MAX_ATTEMPTS",
    "DEFAULT_WAHA_STABLE_STALE_RETRIES",
    "DerivedTextPseudonymizer",
    "GuardDerivedTextPseudonymizationError",
    "WahaHeldMessage",
    "WahaStableBatchOutcome",
    "WahaStableIngestionService",
    "WahaStableIngestionSettings",
    "load_waha_stable_ingestion_settings",
    "pseudonymized_chat_id",
    "redact_text_identifiers",
]

_logger = logging.getLogger("echo_v2.services.waha_stable_ingestion")

WAHA_STABLE_MAX_ATTEMPTS_ENV = "WAHA_STABLE_PSEUDONYMIZATION_MAX_ATTEMPTS"
WAHA_STABLE_BACKOFF_SECONDS_ENV = "WAHA_STABLE_PSEUDONYMIZATION_BACKOFF_SECONDS"
WAHA_STABLE_STALE_RETRIES_ENV = "WAHA_STABLE_PSEUDONYMIZATION_STALE_RETRIES"

#: Model-stage delivery attempts per transported triple before the
#: failure record turns terminal (a terminal MODEL-UNUSABLE record then
#: ingests through the deterministic-identifier-only fallback on the
#: next redelivery; every other code fast-fails fail-closed). Reduced
#: 5 → 3 by owner decision (2026-12-24): every successful retry
#: recovery in the production-shape replay occurred within the first
#: two retries, and the third attempt halves the worst-case
#: fallback-to-analysis delay (~28 min → ~13.7 min end-to-end).
DEFAULT_WAHA_STABLE_MAX_ATTEMPTS = 3
#: Exponential backoff base for held-message retries.
DEFAULT_WAHA_STABLE_BACKOFF_SECONDS = 60
#: E-registry compare-and-swap retries (a concurrent batch for the same
#: chat committed first; the caller reloads state and re-runs).
DEFAULT_WAHA_STABLE_STALE_RETRIES = 3

#: Model-unusable failure codes (Phase 2E partial-pseudonymization
#: policy, point 5) — defined in the leaf module
#: :mod:`echo_v2.services.waha_stable_policy` (shared with the
#: media-enrichment pipeline) and re-exported here for API
#: compatibility: after the bounded redelivery attempts exhaust, a
#: message whose pseudonymization failed for one of these codes
#: ingests through the deterministic-identifier-only FALLBACK — the
#: technical identifiers stay mandatorily redacted, unresolved
#: personal names stay verbatim, and no model output is persisted.
#: Every other code (technical privacy, registry integrity, invalid
#: envelopes) remains fail-closed.

#: The sanitized-payload media type → GOWS message key (the parser's
#: ``_MEDIA_KEYS`` inverse). Only these media fields survive into the
#: sanitized payload — everything else (fileName, contextInfo, quoted
#: content, contacts) is dropped.
_MEDIA_TYPE_TO_KEY = {
    "audio": "audioMessage",
    "image": "imageMessage",
    "video": "videoMessage",
    "document": "documentMessage",
    "sticker": "stickerMessage",
}

# Domain-separated HMAC token for identifier-shaped text runs (phone
# numbers, JIDs, LIDs). Deterministic under the secret: the same number
# maps to the same opaque token forever (context consistency) with no
# plaintext mapping stored anywhere.
_TEXT_IDENTIFIER_DOMAIN = "guard-text-identifier-v1"
#: A WhatsApp JID/LID shape (with one optional device suffix, and the
#: optional hyphenated composite user part of LEGACY group ids:
#: ``<creator-phone>-<creation-timestamp>@g.us`` — the whole JID is one
#: opaque identifier, so the creator's phone digits are never left
#: exposed for short components that fall below the phone-digit
#: threshold). No digit floor: the known server namespace proves the
#: run is an identifier, so even a short LID (``123456@lid``) or group
#: id is always redacted. The bot namespace (``@bot``) is included —
#: an AI-assistant JID inside message text is a third-party
#: identifier exactly like a phone JID.
_JID_TOKEN = re.compile(
    r"[0-9]+(?:-[0-9]+)?(?::[0-9]+)?@"
    r"(?:s\.whatsapp\.net|c\.us|lid|bot|g\.us|newsletter)"
)
#: A phone-number-shaped run: a leading ``+`` optional, then ≥9 total
#: digits with separators including parentheses and slashes (a shorter
#: digit run is a number, a price, a time — preserved).
_PHONE_TOKEN = re.compile(r"\+?[0-9][0-9\s\-.()/]{6,}[0-9]")
#: Minimum digit count for a redacted PHONE run (JID/LID shapes are
#: always redacted — the server suffix proves they are identifiers).
_MIN_REDACT_DIGITS = 9

_SUPPRESS_EXCLUDED_CHAT = "excluded_chat"

#: Terminal failure codes whose rejection condition is a PURE
#: structural check over the raw envelope (chat/sender identity shape,
#: envelope parseability): the gate re-validates these on every
#: redelivery, so a canonicalizer/parser fix SELF-HEALS existing
#: terminal records on the agent's next redelivery (the record is
#: cleared and the message re-ingests through the normal path)
#: without any operator database surgery. Model-stage and
#: environmental codes never re-validate here — their conditions are
#: not pure functions of the payload.
_REVALIDATABLE_FAILURE_CODES = frozenset(
    {"chat_identity_invalid", "sender_identity_invalid", "envelope_invalid"}
)


@dataclass(frozen=True)
class WahaStableIngestionSettings:
    """Stable-mode ingestion knobs (all optional, safe defaults)."""

    max_attempts: int = DEFAULT_WAHA_STABLE_MAX_ATTEMPTS
    backoff_base_seconds: int = DEFAULT_WAHA_STABLE_BACKOFF_SECONDS
    stale_retries: int = DEFAULT_WAHA_STABLE_STALE_RETRIES
    wfm_exempt_user_ids: frozenset[str] = frozenset()


def load_waha_stable_ingestion_settings(
    environ: Mapping[str, str] | None = None,
) -> WahaStableIngestionSettings:
    """Parse the stable-ingestion configuration; invalid values fail loudly."""
    source = os.environ if environ is None else environ

    def _int(name: str, default: int) -> int:
        raw = (source.get(name) or "").strip()
        try:
            return int(raw) if raw else default
        except ValueError as exc:
            raise ValueError(f"invalid {name}={raw!r}: expected an integer") from exc

    try:
        wfm_exempt_user_ids = frozenset(
            str(UUID(value.strip()))
            for value in (
                source.get("WFM_PSEUDONYMIZATION_EXEMPT_USER_IDS") or ""
            ).split(",")
            if value.strip()
        )
    except ValueError as exc:
        raise ValueError(
            "WFM_PSEUDONYMIZATION_EXEMPT_USER_IDS requires Echo user UUIDs"
        ) from exc

    settings = WahaStableIngestionSettings(
        max_attempts=_int(
            WAHA_STABLE_MAX_ATTEMPTS_ENV, DEFAULT_WAHA_STABLE_MAX_ATTEMPTS
        ),
        backoff_base_seconds=_int(
            WAHA_STABLE_BACKOFF_SECONDS_ENV, DEFAULT_WAHA_STABLE_BACKOFF_SECONDS
        ),
        stale_retries=_int(
            WAHA_STABLE_STALE_RETRIES_ENV, DEFAULT_WAHA_STABLE_STALE_RETRIES
        ),
        wfm_exempt_user_ids=wfm_exempt_user_ids,
    )
    if (
        settings.max_attempts < 1
        or settings.backoff_base_seconds < 1
        or settings.stale_retries < 0
    ):
        raise ValueError(
            "invalid stable WAHA ingestion settings: max attempts and backoff"
            " must be positive, stale retries non-negative"
        )
    return settings


def redact_text_identifiers(text_value: str, secret: bytes) -> str:
    """Replace identifier-shaped text runs with stable HMAC tokens.

    Phone numbers, JIDs and LIDs inside message text are third-party
    identifying data: each matching run becomes ``#<8 hex>`` — an HMAC
    of the digit sequence under the dedicated secret (domain-separated
    from every registry fingerprint), so the same number always maps to
    the same token (context and cross-message consistency) while no
    plaintext mapping is ever stored.

    Technical identifiers and phone numbers are detected SEPARATELY: a
    WhatsApp JID/LID shape (digits + optional device suffix + a known
    server namespace) is ALWAYS redacted regardless of its digit count
    — the server suffix proves it is an identifier, so a short LID
    like ``123456@lid`` can never survive — while a bare
    phone-number-shaped run keeps the ≥9-digit threshold (prices,
    times and short numeric text are preserved). Applied BEFORE the
    model call and to the persisted text; one left-to-right pass per
    class so an already-redacted token is never re-transformed.
    """

    def _token(digits: str) -> str:
        digest = hmac.new(
            secret,
            f"{_TEXT_IDENTIFIER_DOMAIN}:{digits}".encode(),
            hashlib.sha256,
        ).hexdigest()[:8]
        return f"#{digest}"

    def _jid_token(match: re.Match[str]) -> str:
        # A JID/LID shape is an identifier by construction — the server
        # suffix is the proof, so the phone-digit threshold never applies.
        # The hyphenated composite user part of a legacy group id keeps
        # its STRUCTURE in the hashed input: ``12345-678`` and
        # ``123456-78`` are different groups and must never collide
        # (the server and any device suffix are dropped exactly like
        # every previously supported format, whose token generation is
        # byte-identical to before).
        user = match.group(0).partition("@")[0].partition(":")[0]
        if "-" in user:
            return _token(user)
        return _token(re.sub(r"\D", "", match.group(0)))

    def _phone_token(match: re.Match[str]) -> str:
        digits = re.sub(r"\D", "", match.group(0))
        if len(digits) < _MIN_REDACT_DIGITS:
            return match.group(0)
        return _token(digits)

    redacted = _JID_TOKEN.sub(_jid_token, text_value)
    return _PHONE_TOKEN.sub(_phone_token, redacted)


#: The canonical chat server suffixes (WhatsApp namespaces — see the
#: Phase 2A registry's supported server sets). All are valid opaque
#: chat-id suffixes, including the dotless ``lid``, ``bot``,
#: ``newsletter`` and ``broadcast`` (an ``@bot`` suffix marks an
#: AI-assistant chat; a ``@broadcast`` suffix marks an incoming
#: broadcast-list chat).
_CHAT_SERVERS = frozenset(
    {"s.whatsapp.net", "c.us", "lid", "bot", "g.us", "newsletter", "broadcast"}
)


def pseudonymized_chat_id(scope: str, server: str) -> str:
    """The opaque stable-mode chat identifier: ``<scope hex>@<server>``.

    The user part IS the Phase 2A scope fingerprint (a domain-separated
    HMAC of (monitored child, canonical chat) — already the only scope
    representation the registries persist), so the stored chat id is
    opaque, stable per (child, chat) and structurally re-derivable into
    the registry scope at any later point (the derived-text boundary
    needs it after ingestion). The server suffix is preserved verbatim
    (``s.whatsapp.net`` / ``lid`` / ``bot`` / ``g.us`` /
    ``newsletter`` / ``broadcast`` — including the dotless namespaces)
    so every downstream
    suffix-based branch (newsletter routing, group detection, bot-chat
    detection, display precedence) keeps working unchanged.
    """
    if not scope or "@" in scope:
        raise ValueError("a scope fingerprint is required for the chat id")
    if server not in _CHAT_SERVERS:
        raise ValueError("a chat server suffix is required for the chat id")
    return f"{scope}@{server}"


def chat_server_of(canonical_chat_id: str) -> str:
    """The server suffix of a canonical chat id (``g.us`` etc.)."""
    _, _, server = canonical_chat_id.rpartition("@")
    if not server:
        raise ValueError("a canonical chat id carries a server suffix")
    return server


def add_roster_alias(
    roster: dict[str, list[str]], label: str, push_name: str | None
) -> None:
    """Add a name-shaped push name to the roster (transient only).

    Shared by every stable-pseudonymized ingestion provider (WAHA and
    Baileys): the trusted roster is batch-local display-name evidence
    per P label, never persisted. Identifier-shaped or blank push
    names are dropped, never refused — a participant whose display name
    is a phone number simply has no roster evidence this batch (the
    Phase 2B request validation refuses identifier-shaped roster
    aliases).
    """
    if not push_name or not push_name.strip() or len(push_name) > 128:
        return
    if "@" in push_name or re.search(r"[0-9]{4,}", push_name):
        return
    aliases = roster.setdefault(label, [])
    if push_name not in aliases:
        aliases.append(push_name)


class ChildNameResolver(Protocol):
    async def get_user_info_by_id(
        self, user_id: str
    ) -> tuple[str, str | None] | None: ...


class _WahaConnectionReader(Protocol):
    async def get_by_provider_id(
        self, provider: str, provider_connection_id: str
    ) -> Any: ...


@dataclass(frozen=True)
class WahaHeldMessage:
    """One message not persisted, with its sanitized failure code.

    ``recorded`` marks content/model-stage failures that were durably
    recorded in ``waha_ingestion_failures`` (bounded retries);
    environmental and collateral holds carry ``recorded=False`` — the
    agent's redelivery re-checks them without a model call and without
    consuming a retry budget.

    ``terminal`` marks holds whose failure record has exhausted its
    bounded attempts AND is not fallback-eligible: Echo has
    permanently refused the message until an operator clears the
    condition. The route surfaces exactly these as the per-message
    ``rejected`` list (the agent 1.2 delivery contract): the agent
    parks them instead of retrying forever. A hold is never both
    terminal and persisted — a terminal flag never ACKs anything.
    """

    message: WahaInboxMessage
    failure_code: str
    recorded: bool
    terminal: bool = False


def _sanitized_marker(payload: str) -> dict[str, Any] | None:
    """The ``EchoStable`` marker of a sanitized row, if any (pure JSON
    read; the sanitized payload is trusted-shape by construction)."""
    try:
        envelope = json.loads(payload)
    except (ValueError, TypeError):
        return None
    if not isinstance(envelope, dict):
        return None
    marker = envelope.get("EchoStable")
    return marker if isinstance(marker, dict) else None


def _is_nonapplicable_edit_sanitized(data: str) -> bool:
    """Whether a SANITIZED row is a non-applicable edit outcome (the
    durable ``EchoStable.suppress`` marker: edit_encrypted,
    edit_unresolved, edit_malformed, edit_unsupported,
    edit_missing_target). Used by the atomic no-downgrade re-check at
    commit time."""
    marker = _sanitized_marker(data)
    reason = marker.get("suppress") if marker else None
    return isinstance(reason, str) and reason.startswith("edit_")


def _sanitized_edit_recovery(data: str) -> str | None:
    """The opaque target id of a sanitized non-applicable edit's
    privacy-safe recovery fields (belt-and-braces identity matching
    for the re-check; None when absent)."""
    marker = _sanitized_marker(data)
    if not marker:
        return None
    recovery = marker.get("edit_recovery")
    if isinstance(recovery, dict):
        target = recovery.get("target")
        if isinstance(target, str) and target:
            return target
    return None


@dataclass(frozen=True)
class WahaStableBatchOutcome:
    """The stable-mode batch result the route ACKs from.

    ``persisted`` are the sanitized inbox rows durably committed
    (inserted or revised — the exact triples to ACK).
    ``duplicates`` are wire messages identical to already-stored rows
    (ACKed verbatim, zero model calls). ``held`` messages were NOT
    persisted and must NOT be ACKed. Statistics carry sanitized,
    aggregate-only telemetry.
    """

    persisted: tuple[WahaInboxMessage, ...]
    duplicates: tuple[WahaInboxMessage, ...]
    held: tuple[WahaHeldMessage, ...]
    inserted: int
    updated: int
    model_calls: int = 0
    input_tokens: int | None = None
    output_tokens: int | None = None
    pseudonymize_ms: float = 0.0
    review_required: int = 0
    registry_conflicts: int = 0
    stale_retries: int = 0
    fully_pseudonymized: int = 0
    partially_pseudonymized: int = 0
    unresolved_name_mentions: int = 0
    model_unavailable_fallback: int = 0


@dataclass
class _Prepared:
    """One parsed wire message with its transient identity resolution."""

    message: WahaInboxMessage
    fields: WahaEnvelopeFields
    child_id: str
    canonical_chat: str
    scope: str
    server: str
    history_sync: bool
    fallback: bool = False
    sender_identity: str | None = None
    label: str | None = None

    @property
    def is_inbound(self) -> bool:
        return not self.fields.is_from_me


@dataclass
class _BatchStats:
    model_calls: int = 0
    input_tokens: int | None = None
    output_tokens: int | None = None
    pseudonymize_ms: float = 0.0
    review_required: int = 0
    registry_conflicts: int = 0
    stale_retries: int = 0
    fully_pseudonymized: int = 0
    partially_pseudonymized: int = 0
    unresolved_name_mentions: int = 0
    model_unavailable_fallback: int = 0

    def observe(self, result: GuardPseudonymizationResult) -> None:
        self.model_calls += result.calls
        self.pseudonymize_ms += result.latency_ms
        if result.input_tokens is not None:
            self.input_tokens = (self.input_tokens or 0) + result.input_tokens
        if result.output_tokens is not None:
            self.output_tokens = (self.output_tokens or 0) + result.output_tokens
        if result.status == "ready" and result.messages is not None:
            # Per-message partial classification (aggregate telemetry only
            # — no raw names; the Phase 2E policy's recall measurement).
            self.fully_pseudonymized += sum(
                1
                for message in result.messages
                if not result.unresolved_by_message.get(message.message_id)
            )
            self.partially_pseudonymized += sum(
                1
                for message in result.messages
                if result.unresolved_by_message.get(message.message_id)
            )
            self.unresolved_name_mentions += result.unresolved_name_mentions


class WahaStableIngestionService:
    """The stable-pseudonymized WAHA batch ingestion orchestrator."""

    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        inbox: Any,
        failures: WahaIngestionFailureRepository,
        connections: _WahaConnectionReader,
        messages: MessageRepository,
        users: ChildNameResolver,
        identity_registry: GuardParticipantIdentityRegistry,
        pseudonymization: GuardPseudonymizationService,
        hmac_secret: bytes,
        excluded_chat_ids: frozenset[str] = frozenset(),
        settings: WahaStableIngestionSettings | None = None,
        ai_usage: AiUsageRecorder | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._inbox = inbox
        self._failures = failures
        self._connections = connections
        self._messages = messages
        self._users = users
        self._identity_registry = identity_registry
        self._pseudonymization = pseudonymization
        self._secret = hmac_secret
        # Canonicalize the excluded set once (the ingestion wiring passes
        # the Green-format bot chat id ``…@c.us``; the authoritative
        # equivalence makes it equal the ``@s.whatsapp.net`` form, so the
        # exclusion can never silently miss on rendering differences).
        self._excluded = frozenset(
            identity.value
            for identity in (
                canonicalize_chat_identity(chat_id) for chat_id in excluded_chat_ids
            )
            if identity.status == "resolved" and identity.value is not None
        )
        self._settings = settings or WahaStableIngestionSettings()
        self._ai_usage = ai_usage
        # In-process per-scope serialization (bounded stripes): reduces
        # wasted concurrent model work for the same chat inside one
        # process; the database advisory locks + version CAS remain the
        # cross-process fence.
        self._stripes = [asyncio.Lock() for _ in range(64)]

    # -- public entry point ---------------------------------------------

    async def ingest_batch(
        self, batch_id: str, messages: Sequence[WahaInboxMessage]
    ) -> WahaStableBatchOutcome:
        """Process one collapsed wire batch (last occurrence per key wins)."""
        duplicates: list[WahaInboxMessage] = []
        held: list[WahaHeldMessage] = []
        persisted: list[WahaInboxMessage] = []
        inserted = updated = 0
        stats = _BatchStats()

        # -- transport deduplication (no model calls for duplicates) ----
        existing = await self._inbox.existing_hashes(
            [(m.session, m.message_id) for m in messages]
        )
        candidates: list[WahaInboxMessage] = []
        for message in messages:
            stored = existing.get((message.session, message.message_id))
            if stored == message.sha256:
                duplicates.append(message)
            else:
                candidates.append(message)

        # -- failure-record gate (terminally held / backed-off) ---------
        work, gated_held, fallback = await self._gate_failures(candidates)
        held.extend(gated_held)

        # -- parse the raw envelopes (transient, never logged) ----------
        parsed: list[tuple[WahaInboxMessage, WahaEnvelopeFields]] = []
        for message in (*work, *fallback):
            try:
                parsed.append((message, parse_envelope_fields(message.data)))
            except (ValueError, TypeError):
                held.append(WahaHeldMessage(message, "envelope_invalid", True))

        # -- edit no-downgrade guard -------------------------------------
        # A NON-APPLICABLE redelivery of an edit event whose stored
        # row already carries an APPLICABLE decrypted revision (the
        # engine's webhook payload, re-delivered by the agent) must
        # never overwrite it — whatever the failure shape: ciphertext
        # (edit_encrypted), unextractable content (edit_unresolved),
        # a malformed payload, an unsupported format, or an
        # unresolvable target. The same (session, message_id) with a
        # new sha256 would otherwise replace the decrypted content
        # with the suppression marker — a downgrade BEFORE the
        # consumer ever sees the row, DURING an active consumer lease,
        # or AFTER successful application (the sanitized applicable
        # row re-parses as applicable, so the guard holds across the
        # whole lifecycle). Applicable incoming edits are legitimate
        # upgrades and always pass; ordinary (non-edit) messages are
        # untouched. The transport's own no-downgrade rule (the
        # agent's delivery registry) normally prevents the redelivery;
        # this is the receiver-side complement, so the invariant holds
        # even against a regressed or foreign producer. The redelivery
        # is acknowledged as received (the agent stops re-sending)
        # without touching the stored revision, content or lease.
        # This parse-time guard is a fast read-then-drop; the ATOMIC
        # completion lives in _commit_rows (SELECT ... FOR UPDATE
        # inside the commit transaction), which closes the concurrent
        # interleaving where an applicable revision lands between
        # this read and the commit.
        def _nonapplicable(fields: WahaEnvelopeFields) -> bool:
            reason = fields.suppress_reason
            return fields.edit_recovery is not None or (
                isinstance(reason, str) and reason.startswith("edit_")
            )

        nonapplicable_edit_keys = [
            (m.session, m.message_id) for m, f in parsed if _nonapplicable(f)
        ]
        if nonapplicable_edit_keys:
            stored_forms = await self._inbox.stored_data(nonapplicable_edit_keys)
            # Within one batch an APPLICABLE edit for an event always
            # outranks a non-applicable form of the same event,
            # whatever their order (the route collapses same-key
            # messages to the last occurrence; this keeps the service
            # contract standalone-safe).
            applicable_keys = {
                (m.session, m.message_id)
                for m, f in parsed
                if not _nonapplicable(f) and f.edit_target_id is not None
            }
            kept: list[tuple[WahaInboxMessage, WahaEnvelopeFields]] = []
            for message, fields in parsed:
                key = (message.session, message.message_id)
                stored_json = stored_forms.get(key)
                if _nonapplicable(fields) and key in applicable_keys:
                    duplicates.append(message)
                    continue
                if not _nonapplicable(fields) or stored_json is None:
                    kept.append((message, fields))
                    continue
                try:
                    stored_fields = parse_envelope_fields(stored_json)
                except (ValueError, TypeError):
                    kept.append((message, fields))
                    continue
                if stored_fields.edit_target_id is None:
                    # the stored revision is not an applicable edit:
                    # ordinary revision flow (an unresolved/malformed
                    # redelivery over an unresolved/malformed row is a
                    # normal update, never a downgrade)
                    kept.append((message, fields))
                    continue
                recovery_target = (fields.edit_recovery or {}).get("target")
                if recovery_target is not None and (
                    stored_fields.edit_target_id != recovery_target
                ):
                    kept.append((message, fields))
                    continue
                duplicates.append(message)
            parsed = kept

        # -- session → monitored child resolution -----------------------
        sessions = sorted({m.session for m, _ in parsed})
        connections = {
            session: await self._connections.get_by_provider_id("waha", session)
            for session in sessions
        }

        # -- the newsletter exemption -----------------------------------
        # Newsletter (@newsletter) posts are published channel content:
        # they NEVER enter the pseudonymization pipeline. They keep the
        # original channel id, text, dedup and revision semantics and
        # are durably written through the EXISTING (legacy) inbox path
        # — zero model calls, zero identity/name-registry allocations,
        # no HMAC scope, and no participant sender identity required.
        # A single batch may mix private, group and newsletter chats;
        # they are handled independently (a pseudonymization failure in
        # a private/group chat never prevents the newsletter write).
        newsletter: list[WahaInboxMessage] = []
        wfm_verbatim: list[WahaInboxMessage] = []

        # -- per-message identity resolution (transient) -----------------
        # The fallback flag propagates by the COMPLETE transported key:
        # a same-batch message sharing only the message id (another
        # session, or a same-session revision with a new digest) keeps
        # the model path.
        fallback_keys = {(m.session, m.message_id, m.sha256) for m in fallback}
        prepared: list[_Prepared] = []
        for message, fields in parsed:
            connection = connections.get(message.session)
            if connection is None or getattr(connection, "id", None) is None:
                # Unknown session: environmental hold, no record — the
                # agent redelivers and linking the session recovers it.
                held.append(WahaHeldMessage(message, "unknown_connection", False))
                continue
            chat = canonicalize_chat_identity(fields.chat_id)
            if chat.status != "resolved" or chat.value is None:
                held.append(WahaHeldMessage(message, "chat_identity_invalid", True))
                continue
            if chat.value.endswith("@newsletter"):
                newsletter.append(message)
                continue
            child_id = str(connection.user_id)
            # Only the server-resolved Echo user UUID can enable the WFM
            # exception; no session or envelope supplied identity can do so.
            if child_id in self._settings.wfm_exempt_user_ids:
                wfm_verbatim.append(message)
                continue
            scope = scope_fingerprint(
                self._secret,
                monitored_child_id=child_id,
                canonical_chat_id=chat.value,
            )
            history_sync = fields.is_history_sync
            sender_identity: str | None = None
            # A structurally suppressed envelope (a bot MESSAGE_EDIT
            # whose target cannot be resolved) needs no participant
            # identity — it is durably received and never routed, so it
            # must never hold on sender attribution (exactly like
            # history-sync replays).
            if (
                not fields.is_from_me
                and not history_sync
                and not fields.suppress_reason
            ):
                identity = self._resolve_sender_identity(fields, chat.value)
                if identity is None:
                    held.append(
                        WahaHeldMessage(message, "sender_identity_invalid", True)
                    )
                    continue
                sender_identity = identity
            prepared.append(
                _Prepared(
                    message=message,
                    fields=fields,
                    child_id=child_id,
                    canonical_chat=chat.value,
                    scope=scope,
                    server=chat_server_of(chat.value),
                    history_sync=history_sync,
                    fallback=(
                        (message.session, message.message_id, message.sha256)
                        in fallback_keys
                    ),
                    sender_identity=sender_identity,
                )
            )
        # Durably record the content-stage holds parsed so far (freshly
        # terminal records come back marked terminal=True).
        held = await self._record_failures(held, batch_id)

        # -- newsletter posts: the existing ingestion path ----------------
        # Written FIRST (durably, before any model call): a later
        # pseudonymization failure in a private/group chat of the same
        # batch can never prevent the newsletter ingestion and ACK.
        # Legacy semantics exactly — original payloads, the shared
        # (session, message_id) dedup, last-writer-wins revisions.
        if newsletter:
            newsletter_result = await self._inbox.ingest_batch(batch_id, newsletter)
            inserted += newsletter_result.inserted
            updated += newsletter_result.updated
            persisted.extend(newsletter)

        # WFM keeps the original envelope and identifiers, but shares the
        # transaction and atomic edit no-downgrade protection.
        if wfm_verbatim:
            before = len(duplicates)
            wfm_result = await self._commit_rows(
                batch_id,
                wfm_verbatim,
                child_id="",
                canonical_chat="",
                staging=None,
                duplicates=duplicates,
                raw_wfm=True,
            )
            inserted += wfm_result.inserted
            updated += wfm_result.updated
            dropped = {(m.session, m.message_id) for m in duplicates[before:]}
            persisted.extend(
                m for m in wfm_verbatim if (m.session, m.message_id) not in dropped
            )

        # -- split by (monitored child, canonical chat) ------------------
        groups: dict[tuple[str, str], list[_Prepared]] = {}
        for item in prepared:
            groups.setdefault((item.child_id, item.canonical_chat), []).append(item)

        # -- process groups concurrently (independent commits) -----------
        # the accumulator receives the ATOMIC no-downgrade re-check's
        # late drops (raced upgrades) - they are ACKed as duplicates
        outcomes = await asyncio.gather(
            *(
                self._process_group(
                    batch_id,
                    child_id,
                    chat,
                    items,
                    stats,
                    duplicates=duplicates,
                )
                for (child_id, chat), items in groups.items()
            )
        )
        for group_persisted, group_result, group_held in outcomes:
            persisted.extend(group_persisted)
            inserted += group_result.inserted
            updated += group_result.updated
            held.extend(group_held)

        return WahaStableBatchOutcome(
            persisted=tuple(persisted),
            duplicates=tuple(duplicates),
            held=tuple(held),
            inserted=inserted,
            updated=updated,
            model_calls=stats.model_calls,
            input_tokens=stats.input_tokens,
            output_tokens=stats.output_tokens,
            pseudonymize_ms=stats.pseudonymize_ms,
            review_required=stats.review_required,
            registry_conflicts=stats.registry_conflicts,
            stale_retries=stats.stale_retries,
            fully_pseudonymized=stats.fully_pseudonymized,
            partially_pseudonymized=stats.partially_pseudonymized,
            unresolved_name_mentions=stats.unresolved_name_mentions,
            model_unavailable_fallback=stats.model_unavailable_fallback,
        )

    # -- identity resolution ----------------------------------------------

    def _resolve_sender_identity(
        self, fields: WahaEnvelopeFields, canonical_chat: str
    ) -> str | None:
        """The canonical third-party sender identity, or ``None`` (hold).

        Authoritative GOWS ``Info.Sender`` only — never inferred from
        display names. A private (1:1) chat's remote party IS the chat
        identity, so a missing sender falls back to the chat JID (an
        exact counterpart equivalence, not a guess); groups and
        broadcast lists have no fallback (a missing sender cannot be
        attributed — the group/list identifier is never a person).
        Newsletter chats never reach this method (the newsletter
        exemption — published channel content requires no participant
        identity). Malformed or unsupported values hold the message.
        """
        raw = fields.sender_id
        if raw is None and not canonical_chat.endswith(
            ("@g.us", "@newsletter", "@broadcast")
        ):
            raw = canonical_chat
        identity = canonicalize_participant_identity(raw)
        if identity.status != "resolved" or identity.value is None:
            return None
        return identity.value

    # -- failure records ---------------------------------------------------

    def _rejection_healed(self, message: WahaInboxMessage, code: str) -> bool:
        """Re-validate one structural terminal rejection (pure, no I/O).

        Returns ``True`` when the condition that created ``code`` no
        longer holds for this payload — the record is stale and the
        message must re-enter the normal path (which re-derives every
        condition fresh). A still-invalid envelope or identity keeps
        the terminal rejection.
        """
        try:
            fields = parse_envelope_fields(message.data)
        except (ValueError, TypeError):
            return False
        if code == "envelope_invalid":
            return True
        if code == "chat_identity_invalid":
            return canonicalize_chat_identity(fields.chat_id).status == "resolved"
        if code == "sender_identity_invalid":
            if (
                fields.is_from_me
                or fields.is_history_sync
                or fields.suppress_reason is not None
            ):
                # No sender identity is required — the exact condition
                # the fresh path gates sender resolution on (a
                # structurally suppressed envelope never holds on
                # attribution), so a revalidated record can never stay
                # terminal for a payload the fresh path would ingest.
                return True
            chat = canonicalize_chat_identity(fields.chat_id)
            if chat.status != "resolved" or chat.value is None:
                return True  # re-derive: the fresh path re-holds it as chat
            return self._resolve_sender_identity(fields, chat.value) is not None
        return False

    async def _gate_failures(
        self, candidates: Sequence[WahaInboxMessage]
    ) -> tuple[list[WahaInboxMessage], list[WahaHeldMessage], list[WahaInboxMessage]]:
        """Split candidates into failure-gated holds, fallback work and
        re-attemptable work.

        A terminally held payload, or one inside its backoff window,
        fast-fails WITHOUT any model call — the bounded-retry contract.
        A TERMINAL record whose code is model-unusable
        (``WAHA_STABLE_FALLBACK_ELIGIBLE_CODES``) has exhausted its
        bounded retries and routes to the deterministic-identifier-only
        FALLBACK (Phase 2E policy point 5) instead of holding forever:
        technical identifiers stay redacted, unresolved personal names
        stay verbatim, and no model output is persisted. Every OTHER
        terminal record is marked ``terminal`` on its hold (the
        per-message ``rejected`` delivery contract) — except structural
        codes (``_REVALIDATABLE_FAILURE_CODES``) whose condition is
        re-validated first: a payload whose rejection no longer holds
        (canonicalizer/parser fix deployed) has its record CLEARED and
        re-enters the normal path, so existing terminal rows self-heal
        on the agent's next redelivery without operator DB surgery.
        """
        if not candidates:
            return list(candidates), [], []
        records = await self._failures.get_many(
            [(m.session, m.message_id, m.sha256) for m in candidates]
        )
        now = datetime.now(timezone.utc)
        work: list[WahaInboxMessage] = []
        gated_held: list[WahaHeldMessage] = []
        fallback: list[WahaInboxMessage] = []
        healed = 0
        for message in candidates:
            record = records.get((message.session, message.message_id, message.sha256))
            if record is not None and record.terminal:
                if record.failure_code in WAHA_STABLE_FALLBACK_ELIGIBLE_CODES:
                    fallback.append(message)
                elif (
                    record.failure_code in _REVALIDATABLE_FAILURE_CODES
                    and self._rejection_healed(message, record.failure_code)
                ):
                    await self._failures.clear_failure(
                        session=message.session,
                        message_id=message.message_id,
                        sha256=message.sha256,
                    )
                    healed += 1
                    work.append(message)
                else:
                    # A gate outcome is NOT a processing attempt: the
                    # retry counter is never incremented without an actual
                    # model attempt (recorded=False — the record keeps its
                    # own attempt count and backoff schedule). terminal=True:
                    # the route surfaces this hold in the per-message
                    # `rejected` list so the agent parks it.
                    gated_held.append(
                        WahaHeldMessage(
                            message, record.failure_code, False, terminal=True
                        )
                    )
            elif record is not None and now < record.next_retry_at:
                gated_held.append(WahaHeldMessage(message, record.failure_code, False))
            else:
                work.append(message)
        if gated_held:
            _logger.info(
                "waha stable ingestion failure gate held=%d reattempt=%d",
                len(gated_held),
                len(work),
            )
        if healed:
            _logger.info(
                "waha stable ingestion failure gate healed=%d (stale terminal"
                " records cleared)",
                healed,
            )
        if fallback:
            _logger.info(
                "waha stable ingestion fallback (bounded retries exhausted)"
                " fallback=%d",
                len(fallback),
            )
        return work, gated_held, fallback

    async def _record_failures(
        self, held: Sequence[WahaHeldMessage], batch_id: str
    ) -> list[WahaHeldMessage]:
        """Persist sanitized failure records (best-effort, never raises).

        Only content/model-stage holds (``recorded=True``) consume the
        bounded retry budget; environmental holds stay unrecorded so
        fixing the environment recovers the message immediately.
        Returns the holds with freshly-terminal records marked
        ``terminal=True`` (the bump is atomic in the repository, so the
        returned record's flag is authoritative) — the route surfaces
        exactly those in the per-message ``rejected`` list.
        """
        out: list[WahaHeldMessage] = []
        for item in held:
            if not item.recorded:
                out.append(item)
                continue
            try:
                record = await self._failures.record_failure(
                    session=item.message.session,
                    message_id=item.message.message_id,
                    sha256=item.message.sha256,
                    failure_code=item.failure_code,
                    batch_id=batch_id,
                    max_attempts=self._settings.max_attempts,
                    backoff_base_seconds=self._settings.backoff_base_seconds,
                )
                terminal = record.terminal and (
                    record.failure_code not in WAHA_STABLE_FALLBACK_ELIGIBLE_CODES
                )
                out.append(replace(item, terminal=item.terminal or terminal))
            except Exception as exc:  # noqa: BLE001 - best-effort diagnostics
                _logger.error(
                    "waha stable ingestion failure record failed code=%s error_type=%s",
                    item.failure_code,
                    type(exc).__name__,
                )
                out.append(item)
        return out

    # -- group processing ---------------------------------------------------

    async def _process_group(
        self,
        batch_id: str,
        child_id: str,
        canonical_chat: str,
        items: list[_Prepared],
        stats: _BatchStats,
        *,
        duplicates: list[WahaInboxMessage] | None = None,
    ) -> tuple[list[WahaInboxMessage], WahaBatchIngestResult, list[WahaHeldMessage]]:
        """Process one (monitored child, chat) group; commits per chunk."""
        stripe = self._stripes[int(items[0].scope[:16], 16) % len(self._stripes)]
        async with stripe:
            return await self._process_group_locked(
                batch_id,
                child_id,
                canonical_chat,
                items,
                stats,
                duplicates=duplicates,
            )

    async def _process_group_locked(
        self,
        batch_id: str,
        child_id: str,
        canonical_chat: str,
        items: list[_Prepared],
        stats: _BatchStats,
        *,
        duplicates: list[WahaInboxMessage] | None = None,
    ) -> tuple[list[WahaInboxMessage], WahaBatchIngestResult, list[WahaHeldMessage]]:
        chat_id = pseudonymized_chat_id(items[0].scope, items[0].server)
        excluded = canonical_chat in self._excluded
        items.sort(
            key=lambda p: (
                p.message.whatsapp_timestamp,
                p.message.seq,
                p.message.message_id,
            )
        )

        fallback_items = [p for p in items if p.fallback]
        model_items = [
            p
            for p in items
            if not p.history_sync
            and not p.fields.suppress_reason
            and not excluded
            and not p.fallback
            and (p.fields.text or "").strip()
        ]
        model_ids = {id(p) for p in model_items}
        passthrough = [p for p in items if id(p) not in model_ids and not p.fallback]

        try:
            return await self._run_group(
                batch_id,
                child_id,
                canonical_chat,
                chat_id,
                excluded,
                model_items,
                passthrough,
                fallback_items,
                stats,
                duplicates=duplicates,
            )
        except GuardIdentityExhaustionError:
            held = [
                WahaHeldMessage(p.message, "identity_exhausted", True) for p in items
            ]
            held = await self._record_failures(held, batch_id)
            return [], WahaBatchIngestResult(0, 0, 0), held
        except (
            GuardIdentitySecretMismatchError,
            GuardIdentityVerificationMissingError,
        ):
            # Operator action required (secret restore/rotation): the
            # agent's redelivery re-checks cheaply — no record.
            return (
                [],
                WahaBatchIngestResult(0, 0, 0),
                [
                    WahaHeldMessage(p.message, "identity_key_mismatch", False)
                    for p in items
                ],
            )
        except GuardIdentityResolutionError:
            stats.registry_conflicts += 1
            held = [
                WahaHeldMessage(p.message, "registry_conflict", True) for p in items
            ]
            held = await self._record_failures(held, batch_id)
            return [], WahaBatchIngestResult(0, 0, 0), held
        except Exception as exc:  # noqa: BLE001 - one chat must not abort the batch
            # Sanitized: only the exception TYPE is logged — never the
            # message or traceback (SQLAlchemy and DB errors can embed
            # statements and raw bind parameters).
            _logger.error(
                "waha stable ingestion group failed error_type=%s",
                type(exc).__name__,
            )
            return (
                [],
                WahaBatchIngestResult(0, 0, 0),
                [
                    WahaHeldMessage(p.message, f"error_{type(exc).__name__}", False)
                    for p in items
                ],
            )

    async def _run_group(
        self,
        batch_id: str,
        child_id: str,
        canonical_chat: str,
        chat_id: str,
        excluded: bool,
        model_items: list[_Prepared],
        passthrough: list[_Prepared],
        fallback_items: list[_Prepared],
        stats: _BatchStats,
        duplicates: list[WahaInboxMessage] | None = None,
    ) -> tuple[list[WahaInboxMessage], WahaBatchIngestResult, list[WahaHeldMessage]]:
        suppress = _SUPPRESS_EXCLUDED_CHAT if excluded else None

        def _item_suppress(item: _Prepared) -> str | None:
            # The chat-level exclusion (the Echo bot's own service chat)
            # or the item's own structural suppression (a MESSAGE_EDIT
            # protocol event — an edit of an earlier message, never a
            # conversational message): durably received, never routed.
            return suppress or item.fields.suppress_reason

        # -- P allocation with name linkage (its own transaction, BEFORE
        # the model call; idempotent on retry). An unmapped sender whose
        # name-shaped push name matches a persisted name key reuses that
        # P — a person previously only MENTIONED keeps their P when they
        # start sending — exclusively: distinct WhatsApp senders are
        # never merged because their names match.
        labeled_items = model_items + passthrough + fallback_items
        senders: list[tuple[str | None, str | None]] = []
        seen: set[str] = set()
        for item in labeled_items:
            identity = item.sender_identity
            if identity is not None and identity not in seen:
                seen.add(identity)
                senders.append((identity, item.fields.push_name))
        if senders and not excluded:
            resolution = await self._identity_registry.resolve_or_allocate_senders(
                child_id, canonical_chat, senders
            )
            for item in labeled_items:
                if item.sender_identity is not None:
                    item.label = resolution.labels[item.sender_identity]

        # -- the trusted roster: this batch's own authoritative GOWS
        # sender display names per P label (transient — a plaintext
        # name-to-P mapping is never persisted; participants without a
        # name-shaped push name in this batch have no entry).
        roster: dict[str, list[str]] = {}
        for item in labeled_items:
            if item.is_inbound and item.label and not item.history_sync:
                self._add_roster_alias(roster, item.label, item.fields.push_name)

        # The deterministic-identifier-only FALLBACK rows (Phase 2E
        # policy point 5): bounded model retries exhausted; ingestion
        # proceeds with mandatory technical redaction and unresolved
        # personal names verbatim — no model output is persisted, no
        # name keys staged, monitoring continues. They commit right
        # here (they need no context, child name or model call — only
        # the P labels allocated above) so a later model failure can
        # never hold them again.
        persisted: list[WahaInboxMessage] = []
        inserted = updated = 0
        fallback_rows = [
            self._sanitized_row(
                p,
                chat_id,
                redact_text_identifiers(p.fields.text or "", self._secret),
                _item_suppress(p),
            )
            for p in fallback_items
        ]
        if fallback_rows:
            fallback_result = await self._commit_rows(
                batch_id,
                fallback_rows,
                child_id=child_id,
                canonical_chat=canonical_chat,
                staging=None,
                duplicates=duplicates,
            )
            persisted.extend(fallback_rows)
            inserted += fallback_result.inserted
            updated += fallback_result.updated
            stats.model_unavailable_fallback += len(fallback_rows)

        # -- previously pseudonymized context (byte-identical) ----------
        context: list[GuardPseudonymizationMessage] = []
        if model_items:
            earliest = min(
                p.message.whatsapp_timestamp for p in model_items + passthrough
            )
            new_ids = {p.message.message_id for p in model_items + passthrough}
            rows = await self._messages.list_pseudonymized_context(
                user_id=child_id,
                chat_id=chat_id,
                before=earliest,
                limit=MAX_CONTEXT_MESSAGES,
            )
            context = [
                GuardPseudonymizationMessage(
                    message_id=row.provider_message_id,
                    sender=(
                        MONITORED_CHILD_SENDER
                        if row.direction is MessageDirection.OUTBOUND
                        else (row.sender_name or "")
                    ),
                    text=row.text or "",
                    timestamp=row.timestamp,
                )
                for row in rows
                if row.provider_message_id not in new_ids
            ]

        # -- child name (the preserved monitored-child identity) --------
        child_name: str | None = None
        if model_items:
            user_info = await self._users.get_user_info_by_id(child_id)
            child_name = user_info[1] if user_info else None
            if not (child_name or "").strip():
                return (
                    [],
                    WahaBatchIngestResult(0, 0, 0),
                    [
                        WahaHeldMessage(p.message, "child_name_missing", False)
                        for p in model_items + passthrough
                    ],
                )

        # -- chunks: ≤ MAX_NEW_MESSAGES model messages each ------------
        chunks = [
            model_items[i : i + MAX_NEW_MESSAGES]
            for i in range(0, len(model_items), MAX_NEW_MESSAGES)
        ]
        if not chunks:
            # No model work: commit the sanitized pass-through rows
            # directly (the fallback rows already committed above; no
            # registry state touched).
            sanitized_rows = [
                self._sanitized_row(p, chat_id, None, _item_suppress(p))
                for p in passthrough
            ]
            result = await self._commit_rows(
                batch_id,
                sanitized_rows,
                child_id=child_id,
                canonical_chat=canonical_chat,
                staging=None,
                duplicates=duplicates,
            )
            persisted.extend(sanitized_rows)
            return persisted, result, []

        held: list[WahaHeldMessage] = []
        chunk_context = list(context)
        uncommitted_passthrough = list(passthrough)
        for index, chunk in enumerate(chunks):
            request_messages = tuple(
                GuardPseudonymizationMessage(
                    message_id=p.message.message_id,
                    sender=(
                        MONITORED_CHILD_SENDER if not p.is_inbound else (p.label or "")
                    ),
                    text=redact_text_identifiers(p.fields.text or "", self._secret),
                    timestamp=p.message.whatsapp_timestamp,
                )
                for p in chunk
            )
            outcome = await self._pseudonymize_chunk(
                batch_id,
                child_id=child_id,
                child_name=child_name or "",
                canonical_chat=canonical_chat,
                chat_id=chat_id,
                scope=model_items[0].scope,
                request_messages=request_messages,
                roster=roster,
                context=tuple(chunk_context[-MAX_CONTEXT_MESSAGES:]),
                chunk=chunk,
                passthrough=uncommitted_passthrough if index == 0 else [],
                stats=stats,
                duplicates=duplicates,
            )
            if isinstance(outcome, _ChunkHeld):
                # The chunk's messages are content/model-stage failures
                # (recorded, bounded retries); the not-yet-committed
                # pass-through rows are collateral holds (no record).
                held = [
                    WahaHeldMessage(p.message, outcome.failure_code, True)
                    for p in chunk
                ] + [
                    WahaHeldMessage(p.message, outcome.failure_code, False)
                    for p in uncommitted_passthrough
                ]
                held = await self._record_failures(held, batch_id)
                return persisted, WahaBatchIngestResult(inserted, updated, 0), held
            committed_rows, result, transformed = outcome
            persisted.extend(committed_rows)
            inserted += result.inserted
            updated += result.updated
            chunk_context.extend(transformed)
            uncommitted_passthrough = []
        return persisted, WahaBatchIngestResult(inserted, updated, 0), held

    async def _pseudonymize_chunk(
        self,
        batch_id: str,
        *,
        child_id: str,
        child_name: str,
        canonical_chat: str,
        chat_id: str,
        scope: str,
        request_messages: tuple[GuardPseudonymizationMessage, ...],
        roster: dict[str, list[str]],
        context: tuple[GuardPseudonymizationMessage, ...],
        chunk: list[_Prepared],
        passthrough: list[_Prepared],
        stats: _BatchStats,
        duplicates: list[WahaInboxMessage] | None = None,
    ) -> (
        tuple[
            list[WahaInboxMessage],
            WahaBatchIngestResult,
            list[GuardPseudonymizationMessage],
        ]
        | _ChunkHeld
    ):
        """Run one chunk through the Phase 2B service and commit atomically.

        Bounded concurrency retry: when a concurrent batch for the same
        chat commits new identity keys after this run loaded its state
        (the unified registry's optimistic fence refuses the commit),
        the state reloads and the run re-executes — the model call
        repeats, which is the documented cost of the fence.
        """
        chat_type = (
            "newsletter"
            if canonical_chat.endswith("@newsletter")
            else "group"
            if canonical_chat.endswith("@g.us")
            else "private"
        )
        for _ in range(self._settings.stale_retries + 1):
            state = await self._identity_registry.load_unified_state(
                child_id, canonical_chat
            )
            request = GuardPseudonymizationRequest(
                monitored_child_name=child_name,
                chat_type=chat_type,
                scope=state.scope,
                new_messages=request_messages,
                participant_roster=roster,
                context_messages=context,
                identity_state=state,
                historical_alias_candidates=state.alias_candidates,
            )
            result = await self._pseudonymization.pseudonymize(request)
            stats.observe(result)
            await self._record_ai_usage(child_id, state.scope, result)
            if result.status != "ready" or result.messages is None:
                if result.status == "review_required":  # pragma: no cover
                    stats.review_required += 1
                return _ChunkHeld(result.failure_code or result.status)
            assert result.staged_entities is not None
            staging = self._identity_registry.staged_identity_state(
                state, result.staged_entities
            )
            texts = {message.message_id: message.text for message in result.messages}
            if any(p.message.message_id not in texts for p in chunk):
                # The service maps results 1:1 onto the request messages;
                # a missing mapping is an output-contract violation.
                return _ChunkHeld("output_contract_violation")
            rows = [
                self._sanitized_row(p, chat_id, texts[p.message.message_id], None)
                for p in chunk
            ] + [
                # Chunked commits only run for non-excluded chats, so
                # the item's own structural suppression (a MESSAGE_EDIT
                # protocol event) is the only marker here.
                self._sanitized_row(p, chat_id, None, p.fields.suppress_reason)
                for p in passthrough
            ]
            try:
                result_counts = await self._commit_rows(
                    batch_id,
                    rows,
                    child_id=child_id,
                    canonical_chat=canonical_chat,
                    staging=staging,
                    duplicates=duplicates,
                )
            except GuardIdentityConcurrentAllocationError:
                stats.stale_retries += 1
                continue
            transformed = list(result.messages)
            return rows, result_counts, transformed
        return _ChunkHeld("registry_stale_exhausted")

    async def _commit_rows(
        self,
        batch_id: str,
        rows: Sequence[WahaInboxMessage],
        *,
        child_id: str,
        canonical_chat: str,
        staging: Any | None,
        duplicates: list[WahaInboxMessage] | None = None,
        raw_wfm: bool = False,
    ) -> WahaBatchIngestResult:
        """ONE caller-managed transaction: staged identity keys + inbox rows.

        The staged name-key commit and the sanitized inbox inserts join
        the same transaction — either both commit or neither does (a
        rollback leaves nothing, and the idempotent P labels map to
        the same values on retry). The legacy path's
        ``synchronous_commit = on`` is preserved explicitly for the
        caller-managed variant: the ACK may only be returned after the
        WAL flush.

        THE ATOMIC NO-DOWNGRADE RE-CHECK (the race closure): the
        parse-time guard is a read-then-drop — a concurrent producer
        could commit an APPLICABLE decrypted revision for an event
        between the parse-time read and this commit, and the upsert
        would then overwrite it with the non-applicable form. This
        re-check runs INSIDE the commit transaction with row locks
        (SELECT ... FOR UPDATE on the affected keys): the stored
        revision is re-read under the lock and any non-applicable
        incoming edit whose stored form is NOW an applicable
        decrypted edit is dropped (ACKed as a duplicate through the
        caller's ``duplicates`` accumulator — the producer stops
        re-sending) instead of upserted. The lock serializes any
        concurrent upsert of the same keys until this transaction
        commits, so the decision is authoritative at commit time in
        every interleaving.
        """
        def is_nonapplicable(data: str) -> bool:
            if not raw_wfm:
                return _is_nonapplicable_edit_sanitized(data)
            fields = parse_envelope_fields(data)
            return fields.edit_recovery is not None or (
                isinstance(fields.suppress_reason, str)
                and fields.suppress_reason.startswith("edit_")
            )

        def recovery_target(data: str) -> str | None:
            if not raw_wfm:
                return _sanitized_edit_recovery(data)
            target = (parse_envelope_fields(data).edit_recovery or {}).get("target")
            return target if isinstance(target, str) else None

        if not rows and staging is None:
            return WahaBatchIngestResult(0, 0, 0)
        async with self._session_factory() as session, session.begin():
            await session.execute(text("SET LOCAL synchronous_commit = on"))
            kept_rows = rows
            nonapplicable = [
                r for r in rows if is_nonapplicable(r.data)
            ]
            if nonapplicable:
                stored_forms = await self._inbox.stored_data(
                    [(r.session, r.message_id) for r in nonapplicable],
                    session=session,
                    for_update=True,
                )
                dropped: list[WahaInboxMessage] = []
                kept_rows = []
                for row in rows:
                    stored_json = stored_forms.get((row.session, row.message_id))
                    if stored_json is None or not is_nonapplicable(row.data):
                        kept_rows.append(row)
                        continue
                    try:
                        stored_fields = parse_envelope_fields(stored_json)
                    except (ValueError, TypeError):
                        kept_rows.append(row)
                        continue
                    if stored_fields.edit_target_id is None:
                        kept_rows.append(row)
                        continue
                    recovery = recovery_target(row.data)
                    if recovery is not None and (
                        stored_fields.edit_target_id != recovery
                    ):
                        kept_rows.append(row)
                        continue
                    dropped.append(row)
                if dropped:
                    if duplicates is None:
                        raise RuntimeError(
                            "no-downgrade re-check dropped rows with no"
                            " duplicates accumulator wired"
                        )
                    duplicates.extend(dropped)
                    rows = kept_rows
            if staging is not None:
                await self._identity_registry.commit_staged(
                    child_id, canonical_chat, staging, session=session
                )
            result = await self._inbox.ingest_batch(batch_id, rows, session=session)
            return cast(WahaBatchIngestResult, result)

    def _add_roster_alias(
        self, roster: dict[str, list[str]], label: str, push_name: str | None
    ) -> None:
        add_roster_alias(roster, label, push_name)

    # -- sanitized payload construction --------------------------------

    def _sanitized_row(
        self,
        item: _Prepared,
        chat_id: str,
        pseudonymized_text: str | None,
        suppress_reason: str | None,
    ) -> WahaInboxMessage:
        """The sanitized inbox row for one message (privacy boundary).

        ``sha256`` keeps the agent's ORIGINAL transport digest (ACK
        verification + revision detection); ``data`` is Echo's sanitized
        GOWS-shaped payload with ``content_sha256`` as its digest. The
        monitored child's own identity (direction, own JID, own push
        name) is preserved verbatim; third-party identities are P
        labels; media keeps ONLY the decryption fields (fileName and
        every other envelope field are dropped).
        """
        payload = self._sanitized_payload(
            item, chat_id, pseudonymized_text, suppress_reason
        )
        data = json.dumps(payload, ensure_ascii=False)
        message = item.message
        return WahaInboxMessage(
            session=message.session,
            message_id=message.message_id,
            chat_jid=chat_id,
            whatsapp_timestamp=message.whatsapp_timestamp,
            from_me=message.from_me,
            is_real=message.is_real,
            data=data,
            sha256=message.sha256,
            seq=message.seq,
            agent_first_seen_at=message.agent_first_seen_at,
            batch_id=message.batch_id,
            content_sha256=hashlib.sha256(data.encode("utf-8")).hexdigest(),
        )

    def _sanitized_payload(
        self,
        item: _Prepared,
        chat_id: str,
        pseudonymized_text: str | None,
        suppress_reason: str | None,
    ) -> dict[str, Any]:
        fields = item.fields
        info: dict[str, Any] = {
            "Chat": chat_id,
            "IsFromMe": fields.is_from_me,
        }
        if fields.is_group is not None:
            info["IsGroup"] = fields.is_group
        if suppress_reason is not None:
            # Excluded chat (the Echo bot's own service chat) or a
            # structurally suppressed envelope (an edit that can never
            # be applied): durably received, never routed — the
            # consumer suppresses on this explicit marker (no
            # third-party fields at all). For edit outcomes the
            # privacy-safe RECOVERY fields ride along under
            # ``EchoStable.edit_recovery`` (opaque target id, protocol
            # timestamp and — for encrypted edits — the CIPHERTEXT
            # envelope): the agent deletes its GOWS-side rows after
            # ACK, so this sanitized row is the only recovery source in
            # stable mode, and a future authorized re-processing (e.g.
            # decryption once the provider supports it) needs exactly
            # these fields. Never content, never raw identifiers.
            marker: dict[str, Any] = {"suppress": suppress_reason}
            if fields.edit_recovery is not None:
                marker["edit_recovery"] = fields.edit_recovery
            return {"Info": info, "EchoStable": marker}
        if item.history_sync:
            # History-sync replay: the consumer suppresses before any
            # routing — only a truthy marker survives (the parser treats
            # a non-empty ``SourceWebMsg`` as history sync), never the
            # content.
            return {"Info": info, "SourceWebMsg": {"echoStable": True}}
        if fields.is_from_me:
            # The monitored child's own identity is preserved as agreed.
            if fields.sender_id:
                info["Sender"] = fields.sender_id
            if fields.push_name:
                info["PushName"] = fields.push_name
        else:
            info["Sender"] = item.label
            info["PushName"] = item.label
        if fields.edit_target_id is not None:
            # A bot MESSAGE_EDIT: the sanitized row keeps the protocol
            # shape with the (pseudonymized) edited content, the TARGET
            # message id and the edit's own protocol timestamp (the
            # ordering key — the consumer applies only a same-or-newer
            # edit), never persisting a new conversational message. The
            # target id is an opaque transport identifier, already
            # persisted as the original row's provider_message_id.
            protocol: dict[str, Any] = {
                "type": "MESSAGE_EDIT",
                "key": {"id": fields.edit_target_id},
            }
            if item.fields.edit_timestamp is not None:
                # GOWS serializes int64 as digit strings.
                protocol["timestampMs"] = str(
                    int(item.fields.edit_timestamp.timestamp() * 1000)
                )
            edited: dict[str, Any] = {}
            if pseudonymized_text:
                edited["conversation"] = pseudonymized_text
            elif fields.text == "":
                # A VERIFIED empty-content edit (the parser emits "" only
                # for an explicit empty replacement value — an
                # intentional removal): the explicit empty marker must
                # survive the pseudonymized round trip (including the
                # pass-through path, where no model call produced a
                # pseudonymization). An ABSENT conversation field would
                # re-classify the edit as unresolved content — an absent
                # field is never proof of intentional removal.
                edited["conversation"] = ""
            protocol["editedMessage"] = edited
            return {
                "Info": info,
                "Message": {"protocolMessage": protocol},
            }
        content: dict[str, Any] = {}
        media = fields.media
        if media is not None:
            media_key = _MEDIA_TYPE_TO_KEY[media.media_type]
            media_payload: dict[str, Any] = {
                "URL": media.url,
                "mediaKey": media.media_key,
                "fileSHA256": media.file_sha256,
                "fileLength": str(media.file_length),
            }
            if media.mimetype:
                media_payload["mimetype"] = media.mimetype
            if pseudonymized_text:
                media_payload["caption"] = pseudonymized_text
            content[media_key] = media_payload
        elif pseudonymized_text:
            content["conversation"] = pseudonymized_text
        payload: dict[str, Any] = {"Info": info}
        if content:
            payload["Message"] = content
        return payload

    # -- observability -----------------------------------------------------

    async def _record_ai_usage(
        self, child_id: str, scope: str, result: GuardPseudonymizationResult
    ) -> None:
        """Best-effort AI usage ledger row for one pseudonymization run.

        ``None`` token counts are recorded as missing telemetry (never
        zero); the pseudonymization outcome rides in
        ``usage_details`` — never raw content.
        """
        if self._ai_usage is None or result.calls == 0:
            return
        try:
            cached_tokens, cache_details = extract_cache_usage(result)
            await self._ai_usage.record(
                UsageContext(
                    operation="guard_pseudonymization",
                    provider="openai",
                    model=self._pseudonymization.model,
                    child_user_id=child_id,
                    logical_ref=f"guard_pseudonymization:{child_id}:{scope[:12]}",
                ),
                UsagePayload(
                    usage_type=AiUsageType.TOKENS,
                    status="success" if result.status == "ready" else "error",
                    prompt_tokens=result.input_tokens,
                    completion_tokens=result.output_tokens,
                    cached_tokens=cached_tokens,
                    total_tokens=(
                        (result.input_tokens or 0) + (result.output_tokens or 0)
                        if (
                            result.input_tokens is not None
                            or result.output_tokens is not None
                        )
                        else None
                    ),
                    duration_ms=result.latency_ms,
                    error_type=result.failure_code,
                    usage_details={
                        **cache_details,
                        "pseudonymization_status": result.status,
                        "service_version": result.service_version,
                        "calls": result.calls,
                    },
                ),
            )
        except Exception as exc:  # noqa: BLE001 - best-effort ledger
            _logger.error(
                "pseudonymization ai usage record failed error_type=%s",
                type(exc).__name__,
            )


@dataclass
class _ChunkHeld:
    """A chunk could not be pseudonymized (sanitized code only)."""

    failure_code: str


class DerivedTextPseudonymizer:
    """The media-derived-text pseudonymization boundary (stable mode).

    Wraps the Phase 2B service for text PRODUCED AFTER ingestion by the
    enrichment pipeline (audio transcripts, image/video/link/document
    summaries): the derived text passes through the same
    pseudonymization boundary before it is durably stored in
    ``message_enrichments``. The chat scope is re-derived from the
    persisted pseudonymized chat id (the Phase 2A scope fingerprint is
    its user part), so no raw identifier is needed after ingestion; the
    roster is empty (a plaintext name-to-P mapping is never persisted,
    so display-name roster evidence no longer exists at enrichment time
    — names in derived text resolve to E labels, consistently through
    the durable E registry). On failure a sanitized
    :class:`GuardDerivedTextPseudonymizationError` is raised so the
    enrichment pipeline's existing retry/backoff machinery drives
    bounded retries; the raw derived text is never persisted.
    """

    def __init__(
        self,
        *,
        identity_registry: GuardParticipantIdentityRegistry,
        messages: MessageRepository,
        users: ChildNameResolver,
        pseudonymization: GuardPseudonymizationService,
        hmac_secret: bytes,
        settings: WahaStableIngestionSettings | None = None,
        ai_usage: AiUsageRecorder | None = None,
    ) -> None:
        self._registry = identity_registry
        self._messages = messages
        self._users = users
        self._pseudonymization = pseudonymization
        self._secret = hmac_secret
        self._settings = settings or WahaStableIngestionSettings()
        self._ai_usage = ai_usage

    async def __call__(self, message: Message, text: str) -> str:
        """Pseudonymize one derived text; raises on any non-ready outcome.

        The newsletter exemption: derived text from ``@newsletter``
        channel posts is published channel content — it NEVER enters
        the pseudonymization boundary (zero model calls, no registry
        access) and is stored verbatim, exactly like legacy mode.
        """
        if not (text or "").strip():
            return text
        if (
            str(message.user_id) in self._settings.wfm_exempt_user_ids
            or message.chat_id.endswith("@newsletter")
        ):
            return text
        scope, _, server = message.chat_id.partition("@")
        if not scope or not server:
            raise GuardDerivedTextPseudonymizationError("chat_scope_unavailable")
        child_id = str(message.user_id)
        user_info = await self._users.get_user_info_by_id(child_id)
        child_name = (user_info[1] if user_info else None) or ""
        if not child_name.strip():
            raise GuardDerivedTextPseudonymizationError("child_name_missing")
        if message.direction is MessageDirection.OUTBOUND:
            sender = MONITORED_CHILD_SENDER
        else:
            sender = message.sender_name or ""
            if not PARTICIPANT_LABEL_PATTERN.fullmatch(sender):
                raise GuardDerivedTextPseudonymizationError("sender_identity_invalid")
        chat_type = (
            "newsletter"
            if server == "newsletter"
            else "group"
            if server == "g.us"
            else "private"
        )
        context_rows = await self._messages.list_pseudonymized_context(
            user_id=child_id,
            chat_id=message.chat_id,
            before=message.timestamp,
            limit=MAX_CONTEXT_MESSAGES,
        )
        context = tuple(
            GuardPseudonymizationMessage(
                message_id=row.provider_message_id,
                sender=(
                    MONITORED_CHILD_SENDER
                    if row.direction is MessageDirection.OUTBOUND
                    else (row.sender_name or "")
                ),
                text=row.text or "",
                timestamp=row.timestamp,
            )
            for row in context_rows
            if row.provider_message_id != message.provider_message_id
        )
        request_message = GuardPseudonymizationMessage(
            message_id=message.provider_message_id or str(message.id),
            sender=sender,
            text=redact_text_identifiers(text, self._secret),
            timestamp=message.timestamp,
        )
        for _ in range(self._settings.stale_retries + 1):
            # The unified state loads by the scope fingerprint embedded
            # in the persisted pseudonymized chat id — the RAW chat
            # identifier is never reconstructed (the registry derives
            # the same scope from the opaque token).
            state = await self._registry.load_unified_state_by_scope(child_id, scope)
            result = await self._pseudonymization.pseudonymize(
                GuardPseudonymizationRequest(
                    monitored_child_name=child_name,
                    chat_type=chat_type,
                    scope=scope,
                    new_messages=(request_message,),
                    participant_roster={},
                    context_messages=context,
                    identity_state=state,
                    historical_alias_candidates=state.alias_candidates,
                )
            )
            if self._ai_usage is not None and result.calls > 0:
                try:
                    cached_tokens, cache_details = extract_cache_usage(result)
                    await self._ai_usage.record(
                        UsageContext(
                            operation="guard_pseudonymization",
                            provider="openai",
                            model=self._pseudonymization.model,
                            child_user_id=child_id,
                            logical_ref=(
                                f"guard_pseudonymization:{child_id}:{scope[:12]}"
                            ),
                        ),
                        UsagePayload(
                            usage_type=AiUsageType.TOKENS,
                            status=("success" if result.status == "ready" else "error"),
                            prompt_tokens=result.input_tokens,
                            completion_tokens=result.output_tokens,
                            cached_tokens=cached_tokens,
                            duration_ms=result.latency_ms,
                            error_type=result.failure_code,
                            usage_details={
                                **cache_details,
                                "pseudonymization_status": result.status,
                                "derived_text": True,
                                "calls": result.calls,
                                "service_version": result.service_version,
                            },
                        ),
                    )
                except Exception as exc:  # noqa: BLE001 - best-effort ledger
                    _logger.error(
                        "derived-text ai usage record failed error_type=%s",
                        type(exc).__name__,
                    )
            if result.status != "ready" or result.messages is None:
                raise GuardDerivedTextPseudonymizationError(
                    result.failure_code or result.status
                )
            assert result.staged_entities is not None
            try:
                # The staged name keys commit in their own short
                # transaction (not atomic with the enrichment write): the
                # transform is idempotent — a crash between the two is
                # retried and deterministically reproduces the same labels.
                await self._registry.commit_staged_by_scope(
                    child_id,
                    scope,
                    self._registry.staged_identity_state(state, result.staged_entities),
                )
            except GuardIdentityConcurrentAllocationError:
                continue
            except GuardIdentityResolutionError:
                raise GuardDerivedTextPseudonymizationError(
                    "registry_conflict"
                ) from None
            return result.messages[0].text
        raise GuardDerivedTextPseudonymizationError("registry_stale_exhausted")

    def fallback_text(self, text: str) -> str:
        """The deterministic-identifier-only fallback value (Phase 2E
        partial-pseudonymization policy point 5, mirroring the
        ingestion path): applied by the enrichment pipeline AFTER its
        bounded retries exhaust with a model-unusable code. Mandatory
        technical redaction (phone/JID/LID — the same transform the
        model request already received), personal names verbatim, no
        model call, no name keys staged.
        """
        return redact_text_identifiers(text or "", self._secret)
