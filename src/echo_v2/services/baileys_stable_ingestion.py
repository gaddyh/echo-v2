"""Stable-pseudonymized Baileys message ingestion — the Phase 2E
compatibility step for existing Baileys users.

Extends the stable-pseudonymized identity architecture (the Phase 2A
participant identity registry and the Phase 2B
identity-pseudonymization service, wired into WAHA batch ingestion in
Phase 2C) to children monitored through the Baileys connector — inside
the EXISTING consumer path
(``whatsapp_connector.event_inbox`` → ``BaileysMessageConsumer`` →
``ChatIngestionService`` → ``messages``). No connector, transport,
onboarding or session-management change; no WAHA migration, no
re-pairing, no user deletion. Active only when
``GUARD_IDENTITY_MODE=stable_pseudonymized`` (the default ``legacy``
mode never constructs this service — zero AI calls, byte-identical
ingestion; production stays in legacy mode until the Phase 2E cutover
approval).

This module is a thin adapter plus orchestration glue ONLY: every
substantive identity mechanism is the reused, provider-neutral
implementation — the Phase 2A registry (P allocation with exclusive
name linkage, unified state, staged name keys), the Phase 2B service
(the pinned guardmyteen_ai runtime, its prompts and its deterministic
replacement), the HMAC secret and fingerprint formulas, the persistent
identity mappings, the identifier-text redaction
(:func:`redact_text_identifiers`), the opaque chat identifiers
(:func:`pseudonymized_chat_id` — the Phase 2A scope fingerprint with
the server suffix preserved so every suffix-based downstream branch
keeps working), the previously-pseudonymized context
(``list_pseudonymized_context`` — byte-identical, never re-transformed,
P-contract filtered so legacy-era rows are never context) and the
ambiguous-identity handling (roster links, historical alias
candidates, alternative-identity tokens). No second model, prompt,
registry or pseudonymization implementation exists here.

Flow per claimed consumer batch (the WAHA Phase 2C contract, adapted
to the Baileys ingestion path's transaction boundaries):

claim (unchanged ``claim_batch`` semantics) → parse payloads and resolve
users (transient — never logged) → excluded service chats complete
with no model call and no ingestion (nothing is ever persisted for
them) → newsletter (``@newsletter``) posts bypass pseudonymization
entirely and route through the EXISTING ingestion verbatim (published
channel content; zero model calls, zero registry allocations) →
private/group messages split by (monitored child, canonical chat) →
messages already durably committed under the stable contract (same
connection + this scope's pseudonymized chat id) complete immediately
with no model call (duplicate deliveries and crash-after-commit
redeliveries never re-pseudonymize; a legacy-era row never matches the
pseudonymized chat id) → TX-A: allocate stable P identifiers
(idempotent, BEFORE any model call; a crash afterwards leaves harmless
labels a retry maps identically) → trusted roster from THIS batch's
connector sender display names (transient; a plaintext name→P mapping
is never persisted) → load previously pseudonymized context → Phase 2B
pseudonymization with NO transaction open (≤40-message chunks; each
chunk's context chains the previous chunk's transformed output) →
commit the staged name keys (idempotent, append-only, in their own
transaction BEFORE the messages — a name→P association may never be
lost while its message persists) → route the sanitized
``ProviderMessageEvent`` through the existing ``ChatIngestionService``
into ``messages`` (dedup ``(connection_id, provider_message_id)``) →
the consumer marks the claim processed ONLY after both commits. Every
claimed event receives EXACTLY ONE outcome: completed, failed with a
sanitized code, or DEFERRED when an earlier chunk of its chat held
(the model never ran for it — never charged with a model failure, and
the deferral refunds the claim's attempt increment so the retry budget
counts only EXAMINED attempts: a persistently failing earlier chunk
can never exhaust a deferred event's attempt cap before the event is
examined even once). Two claimed events carrying the SAME durable
message (a redelivery racing its original inside one claim) are
deduplicated to one pseudonymization request — the duplicate shares
its primary's outcome.

Failure contract (the existing Baileys ledger semantics — no
waha_ingestion_failures records): a chat group that cannot be
pseudonymized fails its events with a SANITIZED code (never raw
content, identifiers or exception text) through the consumer's
``mark_failed``; the existing lease-based retry and attempt cap bound
the retries, and every re-run is idempotent (P allocation, staged name
keys and the messages-table dedup all map identically). Groups commit
independently — one chat's failure never blocks unrelated chats.
Nothing raw is ever persisted and there is no legacy fallback. Claim
leases are renewed while model calls run (``touch_claims``), so
pseudonymization latency cannot expire a live worker's claim; a dead
worker's claim still expires and is re-claimed idempotently by another
worker.

Privacy boundary: the connector's ``event_inbox`` row remains the
temporary raw-message transport buffer (an explicitly accepted
transitional limitation, unchanged from legacy mode); the ``messages``
table and every downstream store receive ONLY sanitized values —
P-label senders for inbound (the monitored child's own identity is
preserved on outbound, as agreed), the opaque chat id, pseudonymized
text with identifier-shaped runs replaced by deterministic HMAC tokens,
and media decryption fields WITHOUT the file name. Raw names, phone
numbers, JIDs, LIDs, payloads and message content never reach logs,
telemetry, error codes or AI tracing on this path.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from dataclasses import dataclass

from echo_v2.domain.ai_usage_event import AiUsageType
from echo_v2.persistence.baileys_events import ClaimedBaileysEvent
from echo_v2.persistence.chat_repositories import MessageRepository
from echo_v2.ports.whatsapp import MessageDirection, ProviderMessageEvent
from echo_v2.services.chat_ingestion import ChatIngestionService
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
from echo_v2.services.waha_stable_ingestion import (
    ChildNameResolver,
    WahaStableIngestionSettings,
    add_roster_alias,
    chat_server_of,
    pseudonymized_chat_id,
    redact_text_identifiers,
)

__all__ = [
    "CHUNK_NOT_ATTEMPTED",
    "BaileysStableBatchResult",
    "BaileysStableIngestionService",
    "BaileysStableItem",
]

_logger = logging.getLogger("echo_v2.services.baileys_stable_ingestion")

#: The sanitized failure code for events that were never attempted
#: because an earlier chunk of their chat group held: the ledger's
#: retry re-claims them immediately (they carry no model-failure
#: attribution — the model never ran for them).
CHUNK_NOT_ATTEMPTED = "chunk_not_attempted"


@dataclass(frozen=True)
class BaileysStableItem:
    """One claimed connector message event, parsed and user-resolved.

    Carries the transient resolution the consumer performed (the
    parsed provider-neutral event and its Echo user/connection); the
    raw payload stays inside the claimed envelope and is never logged.
    """

    claimed: ClaimedBaileysEvent
    event: ProviderMessageEvent
    user_id: str
    connection_id: str


@dataclass(frozen=True)
class BaileysStableBatchResult:
    """The stable-mode batch outcome the consumer completes claims from.

    ``completed`` items are durably ingested (or exempt with nothing to
    persist — excluded service chats) and their claims may be marked
    processed. ``failed`` items were NOT persisted as messages and
    carry a sanitized failure code for the ledger; the existing
    lease-based retry and attempt cap drive their reprocessing.
    ``deferred`` items were never examined — an earlier chunk of their
    chat held, so the model never ran for them — and are deferred
    WITHOUT consuming a retry attempt (the consumer's
    ``defer_claimed`` refunds the claim's increment): the attempt
    budget counts only examined attempts, so a persistently failing
    earlier chunk can never exhaust a deferred event's cap before it
    is examined even once. Statistics are sanitized, aggregate-only
    telemetry.
    """

    completed: tuple[BaileysStableItem, ...]
    failed: tuple[tuple[BaileysStableItem, str], ...]
    deferred: tuple[BaileysStableItem, ...] = ()
    model_calls: int = 0
    input_tokens: int | None = None
    output_tokens: int | None = None
    pseudonymize_ms: float = 0.0
    review_required: int = 0
    registry_conflicts: int = 0
    stale_retries: int = 0


@dataclass
class _Prepared:
    """One message event with its transient identity resolution."""

    item: BaileysStableItem
    child_id: str
    canonical_chat: str
    scope: str
    server: str
    sender_identity: str | None = None
    label: str | None = None

    @property
    def is_inbound(self) -> bool:
        return self.item.event.direction is MessageDirection.INBOUND


@dataclass
class _BatchStats:
    """Batch telemetry — the SAME per-message partial classification
    as the WAHA path (the common pseudonymization result drives both;
    aggregate counters only, never raw names)."""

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

    def observe(self, result: GuardPseudonymizationResult) -> None:
        self.model_calls += result.calls
        self.pseudonymize_ms += result.latency_ms
        if result.input_tokens is not None:
            self.input_tokens = (self.input_tokens or 0) + result.input_tokens
        if result.output_tokens is not None:
            self.output_tokens = (self.output_tokens or 0) + result.output_tokens
        if result.status == "ready" and result.messages is not None:
            # Per-message partial classification (aggregate telemetry
            # only — the Phase 2E policy's recall measurement): partial
            # outcomes COMMIT here exactly like the WAHA path; name
            # uncertainty never blocks child safety monitoring.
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


@dataclass
class _ChunkHeld:
    """A chunk could not be pseudonymized (sanitized code only)."""

    failure_code: str


class BaileysStableIngestionService:
    """The stable-pseudonymized Baileys ingestion orchestrator.

    Reuses the Phase 2A registry, the Phase 2B pseudonymization
    service and the provider-neutral stable-ingestion primitives
    (identifier redaction, opaque chat ids, roster filtering, the
    shared retry settings); owns only the Baileys-specific sequencing
    around the EXISTING ``ChatIngestionService``. The commit order is
    the Phase 2C contract adapted to this path: P allocation commits
    before the model call (idempotent), the staged name keys commit
    before their messages (a name→P association may never be lost
    while the message persists), and the consumer marks the claim
    processed only after both are durable — a crash at any point
    leaves the event unprocessed and every re-run idempotent.
    """

    def __init__(
        self,
        *,
        messages: MessageRepository,
        ingestion: ChatIngestionService,
        users: ChildNameResolver,
        identity_registry: GuardParticipantIdentityRegistry,
        pseudonymization: GuardPseudonymizationService,
        hmac_secret: bytes,
        excluded_chat_ids: frozenset[str] = frozenset(),
        settings: WahaStableIngestionSettings | None = None,
        ai_usage: AiUsageRecorder | None = None,
    ) -> None:
        self._messages = messages
        self._ingestion = ingestion
        self._users = users
        self._identity_registry = identity_registry
        self._pseudonymization = pseudonymization
        self._secret = hmac_secret
        # Canonicalized once (the authoritative equivalences make the
        # Green-format ``…@c.us`` bot chat id equal the
        # ``@s.whatsapp.net`` form, so the exclusion can never
        # silently miss on rendering differences).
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

    async def process_batch(
        self, items: Sequence[BaileysStableItem]
    ) -> BaileysStableBatchResult:
        """Process one claimed consumer batch (all events of one claim)."""
        completed: list[BaileysStableItem] = []
        failed: list[tuple[BaileysStableItem, str]] = []
        stats = _BatchStats()
        prepared: list[_Prepared] = []

        for item in items:
            chat = canonicalize_chat_identity(item.event.chat_id)
            if chat.status != "resolved" or chat.value is None:
                failed.append((item, "chat_identity_invalid"))
                continue
            if chat.value in self._excluded:
                # The Echo bot's own service chat: durably received,
                # never routed — no model call, no registry allocation,
                # nothing persisted (the claim still completes, exactly
                # like the legacy path's ingestion skip).
                completed.append(item)
                continue
            if (
                str(item.user_id) in self._settings.wfm_exempt_user_ids
                or chat.value.endswith("@newsletter")
            ):
                # The newsletter exemption: published channel content
                # NEVER enters the pseudonymization pipeline — the
                # original event routes through the EXISTING ingestion
                # path verbatim (zero model calls, zero identity/name
                # registry allocations), ingested BEFORE any private/
                # group work so a pseudonymization failure in a
                # conversation chat can never prevent channel ingestion.
                error = await self._ingest_verbatim(item)
                if error is None:
                    completed.append(item)
                else:
                    failed.append((item, error))
                continue
            scope = scope_fingerprint(
                self._secret,
                monitored_child_id=item.user_id,
                canonical_chat_id=chat.value,
            )
            sender_identity: str | None = None
            if item.event.direction is MessageDirection.INBOUND:
                identity = self._resolve_sender_identity(item.event, chat.value)
                if identity is None:
                    failed.append((item, "sender_identity_invalid"))
                    continue
                sender_identity = identity
            prepared.append(
                _Prepared(
                    item=item,
                    child_id=item.user_id,
                    canonical_chat=chat.value,
                    scope=scope,
                    server=chat_server_of(chat.value),
                    sender_identity=sender_identity,
                )
            )

        # -- split by (monitored child, canonical chat) ------------------
        groups: dict[tuple[str, str], list[_Prepared]] = {}
        for entry in prepared:
            groups.setdefault((entry.child_id, entry.canonical_chat), []).append(entry)

        # -- process groups concurrently (independent commits) -----------
        outcomes = await asyncio.gather(
            *(
                self._process_group(child_id, chat, group_entries, stats)
                for (child_id, chat), group_entries in groups.items()
            )
        )
        deferred: list[BaileysStableItem] = []
        for group_completed, group_failed, group_deferred in outcomes:
            completed.extend(group_completed)
            failed.extend(group_failed)
            deferred.extend(group_deferred)

        return BaileysStableBatchResult(
            completed=tuple(completed),
            failed=tuple(failed),
            deferred=tuple(deferred),
            model_calls=stats.model_calls,
            input_tokens=stats.input_tokens,
            output_tokens=stats.output_tokens,
            pseudonymize_ms=stats.pseudonymize_ms,
            review_required=stats.review_required,
            registry_conflicts=stats.registry_conflicts,
            stale_retries=stats.stale_retries,
        )

    # -- identity resolution ----------------------------------------------

    def _resolve_sender_identity(
        self, event: ProviderMessageEvent, canonical_chat: str
    ) -> str | None:
        """The canonical third-party sender identity, or ``None`` (hold).

        The connector's authoritative ``sender.canonical_id`` only —
        never inferred from display names. A private (1:1) chat's
        remote party IS the chat identity, so a missing sender falls
        back to the chat JID (an exact counterpart equivalence, not a
        guess — the same semantics as WAHA); groups have no fallback (a
        missing sender cannot be attributed). Newsletter chats never
        reach this method (the newsletter exemption). Malformed or
        unsupported values hold the message.
        """
        raw = event.sender_id
        if raw is None and not canonical_chat.endswith(("@g.us", "@newsletter")):
            raw = canonical_chat
        identity = canonicalize_participant_identity(raw)
        if identity.status != "resolved" or identity.value is None:
            return None
        return identity.value

    # -- verbatim ingestion (the newsletter exemption) ----------------------

    async def _ingest_verbatim(self, item: BaileysStableItem) -> str | None:
        """Route one exempt WFM or newsletter event through the legacy path.

        Returns ``None`` on success or a sanitized failure code; never
        raises (the consumer's ledger drives the retry).
        """
        try:
            await self._ingestion.ingest_message(
                item.event,
                user_id=item.user_id,
                connection_id=item.connection_id,
            )
            return None
        except Exception as exc:  # noqa: BLE001 - sanitized code only
            _logger.error(
                "baileys stable newsletter ingestion failed error_type=%s",
                type(exc).__name__,
            )
            return f"error_{type(exc).__name__}"

    # -- group processing ---------------------------------------------------

    async def _process_group(
        self,
        child_id: str,
        canonical_chat: str,
        entries: list[_Prepared],
        stats: _BatchStats,
    ) -> tuple[
        list[BaileysStableItem],
        list[tuple[BaileysStableItem, str]],
        list[BaileysStableItem],
    ]:
        """Process one (monitored child, chat) group; commits per chunk."""
        stripe = self._stripes[int(entries[0].scope[:16], 16) % len(self._stripes)]
        async with stripe:
            return await self._process_group_locked(
                child_id, canonical_chat, entries, stats
            )

    async def _process_group_locked(
        self,
        child_id: str,
        canonical_chat: str,
        entries: list[_Prepared],
        stats: _BatchStats,
    ) -> tuple[
        list[BaileysStableItem],
        list[tuple[BaileysStableItem, str]],
        list[BaileysStableItem],
    ]:
        chat_id = pseudonymized_chat_id(entries[0].scope, entries[0].server)
        entries.sort(
            key=lambda p: (p.item.event.timestamp, p.item.event.provider_message_id)
        )

        # -- already-durably-committed fast path (stable contract only),
        # OUTSIDE the group error handling so its outcome is never
        # lost: a redelivered event whose SANITIZED message already
        # persists under the same connection and this scope's
        # pseudonymized chat id is committed — its claim completes with
        # no model call, no identity allocation and no registry
        # mutation (duplicate deliveries and crash-after-commit
        # redeliveries never re-pseudonymize). A legacy-era row (raw
        # chat JID) never matches the opaque pseudonymized id, so it is
        # never mistaken for a stable-pseudonymized row.
        completed: list[BaileysStableItem] = []
        committed_keys: set[tuple[str, str]] = set()
        by_connection: dict[str, list[str]] = {}
        for entry in entries:
            by_connection.setdefault(entry.item.connection_id, []).append(
                entry.item.event.provider_message_id
            )
        for connection_id, message_ids in by_connection.items():
            for message_id in await self._messages.existing_stable_message_ids(
                connection_id=connection_id,
                chat_id=chat_id,
                provider_message_ids=message_ids,
            ):
                committed_keys.add((connection_id, message_id))
        if committed_keys:

            def _is_committed(entry: _Prepared) -> bool:
                return (
                    entry.item.connection_id,
                    entry.item.event.provider_message_id,
                ) in committed_keys

            completed.extend(p.item for p in entries if _is_committed(p))
            entries = [p for p in entries if not _is_committed(p)]
            if not entries:
                return completed, [], []

        # -- same-batch duplicates: two claimed events carrying the SAME
        # durable message (a redelivery racing its original inside one
        # claim). The messages-table dedup persists the message once, so
        # a duplicate must never enter the pseudonymization request
        # (duplicate request message ids are refused as invalid input);
        # it shares its primary's outcome — completed when the message
        # commits, the same failure code when it does not, deferred
        # when the primary was never examined.
        primaries: list[_Prepared] = []
        duplicates: dict[tuple[str, str], list[_Prepared]] = {}
        seen_keys: set[tuple[str, str]] = set()
        for entry in entries:
            key = (entry.item.connection_id, entry.item.event.provider_message_id)
            if key in seen_keys:
                duplicates.setdefault(key, []).append(entry)
            else:
                seen_keys.add(key)
                primaries.append(entry)
        entries = primaries

        def _expand_outcomes(
            run_completed: list[BaileysStableItem],
            run_failed: list[tuple[BaileysStableItem, str]],
            run_deferred: list[BaileysStableItem],
        ) -> tuple[
            list[BaileysStableItem],
            list[tuple[BaileysStableItem, str]],
            list[BaileysStableItem],
        ]:
            outcome_by_key: dict[tuple[str, str], str | None] = {}
            for item in run_completed + run_deferred:
                outcome_by_key[(item.connection_id, item.event.provider_message_id)] = (
                    None
                )
            for item, code in run_failed:
                outcome_by_key[(item.connection_id, item.event.provider_message_id)] = (
                    code
                )
            deferred_keys = {
                (item.connection_id, item.event.provider_message_id)
                for item in run_deferred
            }
            for key, dups in duplicates.items():
                duplicate_code: str | None = outcome_by_key.get(
                    key, "error_outcome_missing"
                )
                if duplicate_code is None:
                    if key in deferred_keys:
                        run_deferred.extend(dup.item for dup in dups)
                    else:
                        run_completed.extend(dup.item for dup in dups)
                else:
                    run_failed.extend((dup.item, duplicate_code) for dup in dups)
            return run_completed, run_failed, run_deferred

        try:
            run_completed, failed, deferred = await self._run_group(
                child_id, canonical_chat, chat_id, entries, stats
            )
            return _expand_outcomes(completed + run_completed, failed, deferred)
        except GuardIdentityExhaustionError:
            return _expand_outcomes(
                completed, [(p.item, "identity_exhausted") for p in entries], []
            )
        except (
            GuardIdentitySecretMismatchError,
            GuardIdentityVerificationMissingError,
        ):
            # Operator action required (secret restore/rotation): the
            # ledger's retry re-checks cheaply — no model re-run.
            return _expand_outcomes(
                completed, [(p.item, "identity_key_mismatch") for p in entries], []
            )
        except GuardIdentityResolutionError:
            stats.registry_conflicts += 1
            return _expand_outcomes(
                completed, [(p.item, "registry_conflict") for p in entries], []
            )
        except Exception as exc:  # noqa: BLE001 - one chat must not abort the batch
            # Sanitized: only the exception TYPE is logged — never the
            # message or traceback (SQLAlchemy and DB errors can embed
            # statements and raw bind parameters).
            _logger.error(
                "baileys stable ingestion group failed error_type=%s",
                type(exc).__name__,
            )
            return _expand_outcomes(
                completed,
                [(p.item, f"error_{type(exc).__name__}") for p in entries],
                [],
            )

    async def _run_group(
        self,
        child_id: str,
        canonical_chat: str,
        chat_id: str,
        entries: list[_Prepared],
        stats: _BatchStats,
    ) -> tuple[
        list[BaileysStableItem],
        list[tuple[BaileysStableItem, str]],
        list[BaileysStableItem],
    ]:
        completed: list[BaileysStableItem] = []
        failed: list[tuple[BaileysStableItem, str]] = []
        deferred: list[BaileysStableItem] = []

        model_items = [p for p in entries if (p.item.event.text or "").strip()]
        passthrough = [p for p in entries if not (p.item.event.text or "").strip()]

        # -- P allocation with name linkage (its own transaction, BEFORE
        # the model call; idempotent on retry). An unmapped sender whose
        # name-shaped display name matches a persisted name key reuses
        # that P — a person previously only MENTIONED keeps their P when
        # they start sending — exclusively: distinct WhatsApp senders
        # are never merged because their names match.
        senders: list[tuple[str, str | None]] = []
        seen: set[str] = set()
        for entry in entries:
            identity = entry.sender_identity
            if identity is not None and identity not in seen:
                seen.add(identity)
                senders.append((identity, entry.item.event.sender_name))
        if senders:
            resolution = await self._identity_registry.resolve_or_allocate_senders(
                child_id, canonical_chat, senders
            )
            for entry in entries:
                if entry.sender_identity is not None:
                    entry.label = resolution.labels[entry.sender_identity]

        # -- the trusted roster: this batch's own authoritative connector
        # sender display names per P label (transient — a plaintext
        # name-to-P mapping is never persisted; participants without a
        # name-shaped display name in this batch have no entry).
        roster: dict[str, list[str]] = {}
        for entry in entries:
            if entry.is_inbound and entry.label:
                add_roster_alias(roster, entry.label, entry.item.event.sender_name)

        # -- previously pseudonymized context (byte-identical, never
        # re-transformed; the P-contract filter keeps legacy-era rows
        # out — they can never be stable-mode context).
        context: list[GuardPseudonymizationMessage] = []
        if model_items:
            earliest = min(p.item.event.timestamp for p in entries)
            new_ids = {p.item.event.provider_message_id for p in entries}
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
        user_info = await self._users.get_user_info_by_id(child_id)
        child_name = user_info[1] if user_info else None
        if not (child_name or "").strip():
            return [], [(p.item, "child_name_missing") for p in entries], []

        # -- chunks: ≤ MAX_NEW_MESSAGES model messages each ------------
        chunks = [
            model_items[i : i + MAX_NEW_MESSAGES]
            for i in range(0, len(model_items), MAX_NEW_MESSAGES)
        ]
        if not chunks:
            # No model work: route the sanitized pass-through events
            # directly (no registry name-key state touched).
            for entry in passthrough:
                error = await self._ingest_sanitized(entry, chat_id, None)
                if error is None:
                    completed.append(entry.item)
                else:
                    failed.append((entry.item, error))
            return completed, failed, deferred

        chunk_context = list(context)
        uncommitted_passthrough = list(passthrough)
        for index, chunk in enumerate(chunks):
            request_messages = tuple(
                GuardPseudonymizationMessage(
                    message_id=p.item.event.provider_message_id,
                    sender=(
                        MONITORED_CHILD_SENDER if not p.is_inbound else (p.label or "")
                    ),
                    text=redact_text_identifiers(p.item.event.text or "", self._secret),
                    timestamp=p.item.event.timestamp,
                )
                for p in chunk
            )
            outcome = await self._pseudonymize_chunk(
                child_id=child_id,
                child_name=child_name or "",
                canonical_chat=canonical_chat,
                request_messages=request_messages,
                roster=roster,
                context=tuple(chunk_context[-MAX_CONTEXT_MESSAGES:]),
                chunk=chunk,
                stats=stats,
            )
            if isinstance(outcome, _ChunkHeld):
                # EVERY claimed event gets exactly one outcome. The
                # held chunk's messages carry the content/model-stage
                # failure code; the events that were NEVER attempted —
                # the uncommitted pass-through events and every LATER
                # chunk (already-committed chunks stay completed) —
                # are DEFERRED with an explicit not-attempted code so
                # the ledger's retry picks them up immediately instead
                # of them silently waiting for the claim lease to
                # expire. They are never charged with a model failure
                # they never ran, and the deferral refunds the claim's
                # attempt increment — the retry budget counts only
                # EXAMINED attempts, so a persistently failing earlier
                # chunk can never exhaust a deferred event's attempt
                # cap before the event is examined even once.
                failed.extend((p.item, outcome.failure_code) for p in chunk)
                not_attempted = list(uncommitted_passthrough)
                not_attempted.extend(
                    p for later_chunk in chunks[index + 1 :] for p in later_chunk
                )
                deferred.extend(p.item for p in not_attempted)
                return completed, failed, deferred
            texts, transformed = outcome
            for entry in chunk:
                error = await self._ingest_sanitized(
                    entry, chat_id, texts[entry.item.event.provider_message_id]
                )
                if error is None:
                    completed.append(entry.item)
                else:
                    failed.append((entry.item, error))
            if uncommitted_passthrough:
                for entry in uncommitted_passthrough:
                    error = await self._ingest_sanitized(entry, chat_id, None)
                    if error is None:
                        completed.append(entry.item)
                    else:
                        failed.append((entry.item, error))
                uncommitted_passthrough = []
            chunk_context.extend(transformed)
        return completed, failed, deferred

    async def _pseudonymize_chunk(
        self,
        *,
        child_id: str,
        child_name: str,
        canonical_chat: str,
        request_messages: tuple[GuardPseudonymizationMessage, ...],
        roster: dict[str, list[str]],
        context: tuple[GuardPseudonymizationMessage, ...],
        chunk: list[_Prepared],
        stats: _BatchStats,
    ) -> tuple[dict[str, str], list[GuardPseudonymizationMessage]] | _ChunkHeld:
        """Run one chunk through the Phase 2B service and commit the
        staged name keys.

        The staged E-state commit precedes the message ingestion (a
        name→P association may never be lost while its message
        persists) and is idempotent/append-only, so a crash between it
        and the ingestion reproduces identical labels on retry. Bounded
        concurrency retry: when a concurrent batch for the same chat
        commits new identity keys after this run loaded its state (the
        unified registry's optimistic fence refuses the commit), the
        state reloads and the run re-executes — the model call repeats,
        which is the documented cost of the fence.
        """
        chat_type = "group" if canonical_chat.endswith("@g.us") else "private"
        for _ in range(self._settings.stale_retries + 1):
            state = await self._identity_registry.load_unified_state(
                child_id, canonical_chat
            )
            result = await self._pseudonymization.pseudonymize(
                GuardPseudonymizationRequest(
                    monitored_child_name=child_name,
                    chat_type=chat_type,
                    scope=state.scope,
                    new_messages=request_messages,
                    participant_roster=roster,
                    context_messages=context,
                    identity_state=state,
                    historical_alias_candidates=state.alias_candidates,
                )
            )
            stats.observe(result)
            await self._record_ai_usage(child_id, state.scope, result)
            if result.status != "ready" or result.messages is None:
                if result.status == "review_required":
                    stats.review_required += 1
                return _ChunkHeld(result.failure_code or result.status)
            assert result.staged_entities is not None
            texts = {message.message_id: message.text for message in result.messages}
            if any(p.item.event.provider_message_id not in texts for p in chunk):
                # The service maps results 1:1 onto the request messages;
                # a missing mapping is an output-contract violation.
                return _ChunkHeld("output_contract_violation")
            staging = self._identity_registry.staged_identity_state(
                state, result.staged_entities
            )
            try:
                await self._identity_registry.commit_staged(
                    child_id, canonical_chat, staging
                )
            except GuardIdentityConcurrentAllocationError:
                stats.stale_retries += 1
                continue
            return texts, list(result.messages)
        return _ChunkHeld("registry_stale_exhausted")

    # -- sanitized event construction --------------------------------

    async def _ingest_sanitized(
        self, entry: _Prepared, chat_id: str, pseudonymized_text: str | None
    ) -> str | None:
        """Route one sanitized event through the existing ingestion path.

        Returns ``None`` on success or a sanitized failure code; never
        raises (the consumer's ledger drives the retry). The messages
        table dedup ``(connection_id, provider_message_id)`` makes the
        re-run after a partial failure idempotent.
        """
        event = entry.item.event
        if event.direction is MessageDirection.INBOUND:
            # Third-party senders become their P label (the stable-mode
            # identity contract; `resolve_sender_labels` validates it).
            sender_id: str | None = entry.label
            sender_name: str | None = entry.label
        else:
            # The monitored child's own identity is preserved as agreed.
            sender_id = event.sender_id
            sender_name = event.sender_name
        sanitized = ProviderMessageEvent(
            event_id=event.event_id,
            connection=event.connection,
            chat_id=chat_id,
            provider_message_id=event.provider_message_id,
            direction=event.direction,
            source=event.source,
            timestamp=event.timestamp,
            kind=event.kind,
            text=pseudonymized_text,
            sender_id=sender_id,
            sender_name=sender_name,
            # Third-party chat display names are never persisted in
            # stable mode: the opaque chat id displays for groups and
            # the P label for private chats (display-only metadata,
            # never serialized into analyzer prompts).
            chat_name=None,
            is_group=event.is_group,
            media_reference=event.media_reference,
            media_download_url=event.media_download_url,
            media_mime_type=event.media_mime_type,
            # A media file name can carry a third-party name — dropped
            # (the WAHA sanitized payload drops ``fileName`` the same
            # way); the decryption fields stay so the existing
            # enrichment path works unchanged.
            media_file_name=None,
            media_size=event.media_size,
        )
        try:
            await self._ingestion.ingest_message(
                sanitized,
                user_id=entry.item.user_id,
                connection_id=entry.item.connection_id,
            )
            return None
        except Exception as exc:  # noqa: BLE001 - sanitized code only
            _logger.error(
                "baileys stable sanitized ingestion failed error_type=%s",
                type(exc).__name__,
            )
            return f"error_{type(exc).__name__}"

    # -- observability -----------------------------------------------------

    async def _record_ai_usage(
        self, child_id: str, scope: str, result: GuardPseudonymizationResult
    ) -> None:
        """Best-effort AI usage ledger row for one pseudonymization run.

        ``None`` token counts are recorded as missing telemetry (never
        zero); the pseudonymization outcome rides in ``usage_details``
        — never raw content.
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
