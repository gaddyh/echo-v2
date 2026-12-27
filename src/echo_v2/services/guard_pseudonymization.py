"""Standalone identity-pseudonymization service (Phase 2B).

Integrates the experimentally validated identity-pseudonymization
runtime (the pinned ``guardmyteen_ai`` package, commit-pinned in
pyproject.toml — the frozen ``identity-pseudonymization-v3`` detection
prompt, plan validation and deterministic replacement) as a standalone
Echo service. The model, prompts and deterministic transform are
reused verbatim — never redesigned, never recreated.

Two-stage contract (AI detection + deterministic replacement):

1. The AI model identifies person-name references in each NEW
   message's exact text and returns a structured plan (mentions with
   exact surfaces, message ids, occurrence indexes, roles and entity
   ids). The pinned runtime repairs rejected plans with targeted
   feedback before giving up.
2. The deterministic implementation validates and applies that plan:
   exact-occurrence locating, boundary validation (Hebrew attached
   prepositions included), participant-link corroboration, child-name
   protection, overlap checks and right-to-left replacement with the
   ``ל־`` connector. An invalid plan is repaired or refused — never
   silently downgraded, never a raw-data fallback.

Division of authority:

- The Phase 2A participant identity registry is the SOLE authority for
  P identifiers: new messages arrive with authoritative preallocated
  P identifiers, the service validates them against the P contract
  and never allocates, renumbers or overrides one. The model may only
  LINK a mention to an existing roster/sender P identifier.
- UNIFIED IDENTITY NAMESPACE (Phase 2C revision): every third-party
  person — active sender or merely mentioned — holds a P identifier
  from the ONE shared allocation sequence of the persistent
  participant identity registry. The request carries the scope's
  unified state (sender and name key mappings); mentioned people whose
  name keys exist keep their P across batches, restarts and days — no
  rotation, no second counter. Ambiguity between KNOWN candidates is
  preserved deterministically as an alternative-identity token
  (``monitored_child/P3``, ``P1/P3``) — never a new identity for the
  ambiguity, never a guessed resolution.

HMAC secret authority (single source): the service is constructed
with the dedicated ``GUARD_IDENTITY_HMAC_SECRET`` and uses it
EXCLUSIVELY — the request never carries a secret, so the service and
the registry can never diverge on
key material. A request built against state loaded under a different
secret refuses loudly (scope-binding failure), never a silently
forked namespace. The secret appears in no log, error or
representation.

Input privacy boundary: never send raw phone numbers, JIDs or LIDs to
the model. Senders are validated P identifiers (or the monitored-child
marker), roster/child aliases are validated name-shaped values
(identifier-shaped aliases are refused), the chat scope is an opaque
token, and previously pseudonymized context messages are passed
through byte-identically. Known child aliases reach the detector
through the pinned runtime's supported
``context.monitored_child_aliases`` input contract.

Result contract: explicit statuses ``ready`` / ``review_required`` /
``unresolved``; transformed messages and staged entity state are
returned ONLY when the deterministic transform fully succeeded, and
the staged entity state only on ``ready`` — a ``review_required`` or
``unresolved`` run never commits candidate transformations or entity
state (no raw-data fallback, no partial persistence). Deterministic
ambiguity resolution (child-alias corroboration and same-name
participant collisions — the two classes the validated runtime itself
defines as safe) converts review runs to ready WITHOUT another model
call and without guessing a specific participant; every other
ambiguity still requires review. Model calls run OUTSIDE any database
transaction: the caller loads registry state first, calls this
service with no transaction open, and commits the staged state +
transformed messages in ONE caller-managed transaction afterwards
(the Phase 2C commit contract). No raw message content, names or
identifiers ever appear in logs, errors, failure codes or object
representations.

Legacy operation: nothing constructs this service unless
``GUARD_PSEUDONYMIZATION_MODEL`` is explicitly configured — zero AI
calls, zero behavior change. The provider is the existing approved
OpenAI infrastructure (the pinned package's ``OpenAIProvider`` over a
plain ``httpx.AsyncClient``); the raw-name detection stage is NEVER
wrapped with a tracing client (no LangSmith) and never routed to an
unapproved provider.
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any, Literal, Protocol

from guardmyteen_ai.identity_pseudonymizer import (
    VERSION as IDENTITY_RUNTIME_VERSION,
)
from guardmyteen_ai.identity_pseudonymizer import (
    ChatIdentityRegistry,
    IdentityPlan,
    IdentityPlanError,
    IdentityPseudonymizer,
    IdentityRun,
)
from guardmyteen_ai.identity_pseudonymizer import (
    _deterministic_alternatives as _runtime_alternative_candidates,
)
from guardmyteen_ai.identity_pseudonymizer import (
    _matches_child_variant as _surface_matches_child_variant,
)
from guardmyteen_ai.identity_pseudonymizer import (
    _roster_names as _runtime_roster_names,
)
from guardmyteen_ai.identity_pseudonymizer import (
    apply_identity_plan as _apply_identity_plan,
)
from guardmyteen_ai.pseudonymization import _normalized

from echo_v2.services.guard_conversation import PARTICIPANT_ID_PATTERN
from echo_v2.services.guard_identity_registry import (
    GuardUnifiedIdentityState,
    key_verification_fingerprint,
)

__all__ = [
    "DEFAULT_GUARD_PSEUDONYMIZATION_MAX_CONCURRENCY",
    "DEFAULT_GUARD_PSEUDONYMIZATION_TIMEOUT_SECONDS",
    "GUARD_PSEUDONYMIZATION_CONTEXT_MESSAGES_ENV",
    "GUARD_PSEUDONYMIZATION_MAX_CONCURRENCY_ENV",
    "GUARD_PSEUDONYMIZATION_MODEL_ENV",
    "GUARD_PSEUDONYMIZATION_PROMPT_CACHING_ENABLED_ENV",
    "GUARD_PSEUDONYMIZATION_SERVICE_VERSION",
    "GUARD_PSEUDONYMIZATION_TIMEOUT_SECONDS_ENV",
    "MONITORED_CHILD_SENDER",
    "GuardPseudonymizationMessage",
    "GuardPseudonymizationRequest",
    "GuardPseudonymizationResult",
    "GuardPseudonymizationService",
    "GuardPseudonymizationSettings",
    "build_guard_pseudonymization_service",
    "load_guard_pseudonymization_settings",
]

_logger = logging.getLogger("echo_v2.services.guard_pseudonymization")

#: Service (adapter) version — bumped when this module's mapping or
#: contract changes. The detection prompt/plan semantics are the
#: pinned package's own ``identity-pseudonymization-v3`` version.
GUARD_PSEUDONYMIZATION_SERVICE_VERSION = "2026-12-27.2"

#: The monitored-child sender marker on request messages (mapped to
#: the envelope form ``"<child name> (monitored child)"`` — the exact
#: shape the validated fixtures and WAHA replay harness use).
MONITORED_CHILD_SENDER = "monitored_child"

#: Chat types the pinned runtime's envelope contract accepts.
CHAT_TYPES = ("private", "group", "newsletter")

# Resource bounds — the input contract. The context cap is the Phase 2B
# requirement (up to 10 previously pseudonymized context messages);
# the new-message cap mirrors the validated WAHA replay harness (40
# new per chat). Together they stay under the pinned runtime's own
# 70-message envelope bound.
MAX_CONTEXT_MESSAGES = 10
MAX_NEW_MESSAGES = 40

#: The roster bound the pinned runtime enforces (serialized bytes).
MAX_ROSTER_BYTES = 100_000

#: Known child aliases are bounded like the runtime's envelope
#: contract (name-shaped values, never the configured name itself).
MAX_CHILD_ALIASES = 16

#: Identifier-shaped values are never display names: an ASCII-digit
#: token (a phone number) or anything containing ``@`` (a JID/LID
#: shape) is refused as a roster or child alias — raw identifiers
#: never reach the model through the roster or alias channel.
_IDENTIFIER_SHAPED = re.compile(r"[0-9]{4,}|.*@.*")

#: Configuration (requirement: dedicated pseudonymization settings).
GUARD_PSEUDONYMIZATION_MODEL_ENV = "GUARD_PSEUDONYMIZATION_MODEL"
GUARD_PSEUDONYMIZATION_TIMEOUT_SECONDS_ENV = "GUARD_PSEUDONYMIZATION_TIMEOUT_SECONDS"
GUARD_PSEUDONYMIZATION_MAX_CONCURRENCY_ENV = "GUARD_PSEUDONYMIZATION_MAX_CONCURRENCY"
GUARD_PSEUDONYMIZATION_CONTEXT_MESSAGES_ENV = "GUARD_PSEUDONYMIZATION_CONTEXT_MESSAGES"
GUARD_PSEUDONYMIZATION_PROMPT_CACHING_ENABLED_ENV = (
    "GUARD_PSEUDONYMIZATION_PROMPT_CACHING_ENABLED"
)

#: Defaults equal the pinned runtime's experimentally validated
#: constructor defaults.
DEFAULT_GUARD_PSEUDONYMIZATION_TIMEOUT_SECONDS = 90.0
DEFAULT_GUARD_PSEUDONYMIZATION_MAX_CONCURRENCY = 4


@dataclass(frozen=True)
class GuardPseudonymizationSettings:
    """Dedicated pseudonymization configuration."""

    model: str
    timeout_seconds: float = DEFAULT_GUARD_PSEUDONYMIZATION_TIMEOUT_SECONDS
    max_concurrency: int = DEFAULT_GUARD_PSEUDONYMIZATION_MAX_CONCURRENCY
    context_message_limit: int = MAX_CONTEXT_MESSAGES
    prompt_caching: bool = False


def load_guard_pseudonymization_settings(
    environ: Mapping[str, str] | None = None,
) -> GuardPseudonymizationSettings | None:
    """Parse the dedicated pseudonymization configuration.

    Returns ``None`` when ``GUARD_PSEUDONYMIZATION_MODEL`` is unset or
    blank — the pseudonymization stage is DISABLED (legacy operation:
    zero AI calls; nothing constructs a provider). Invalid values fail
    loudly (ValueError) — never a silent default.
    """
    source = os.environ if environ is None else environ
    model = (source.get(GUARD_PSEUDONYMIZATION_MODEL_ENV) or "").strip()
    if not model:
        return None
    timeout_raw = (source.get(GUARD_PSEUDONYMIZATION_TIMEOUT_SECONDS_ENV) or "").strip()
    try:
        timeout_seconds = (
            float(timeout_raw)
            if timeout_raw
            else DEFAULT_GUARD_PSEUDONYMIZATION_TIMEOUT_SECONDS
        )
    except ValueError as exc:
        raise ValueError(
            f"invalid {GUARD_PSEUDONYMIZATION_TIMEOUT_SECONDS_ENV}="
            f"{timeout_raw!r}: expected a number of seconds"
        ) from exc
    concurrency_raw = (
        source.get(GUARD_PSEUDONYMIZATION_MAX_CONCURRENCY_ENV) or ""
    ).strip()
    try:
        max_concurrency = (
            int(concurrency_raw)
            if concurrency_raw
            else DEFAULT_GUARD_PSEUDONYMIZATION_MAX_CONCURRENCY
        )
    except ValueError as exc:
        raise ValueError(
            f"invalid {GUARD_PSEUDONYMIZATION_MAX_CONCURRENCY_ENV}="
            f"{concurrency_raw!r}: expected a positive integer"
        ) from exc
    if timeout_seconds <= 0 or max_concurrency <= 0:
        raise ValueError(
            "invalid pseudonymization resource limits: timeout and "
            "concurrency must be positive"
        )
    context_raw = (
        source.get(GUARD_PSEUDONYMIZATION_CONTEXT_MESSAGES_ENV) or ""
    ).strip()
    try:
        context_message_limit = (
            int(context_raw) if context_raw else MAX_CONTEXT_MESSAGES
        )
    except ValueError as exc:
        raise ValueError(
            f"invalid {GUARD_PSEUDONYMIZATION_CONTEXT_MESSAGES_ENV}: expected integer"
        ) from exc
    if not 0 <= context_message_limit <= MAX_CONTEXT_MESSAGES:
        raise ValueError(
            f"invalid {GUARD_PSEUDONYMIZATION_CONTEXT_MESSAGES_ENV}: expected 0 to "
            f"{MAX_CONTEXT_MESSAGES}"
        )
    prompt_caching_raw = source.get(
        GUARD_PSEUDONYMIZATION_PROMPT_CACHING_ENABLED_ENV, "false"
    )
    return GuardPseudonymizationSettings(
        model=model,
        timeout_seconds=timeout_seconds,
        max_concurrency=max_concurrency,
        context_message_limit=context_message_limit,
        prompt_caching=prompt_caching_raw.lower() in ("1", "true", "yes"),
    )


@dataclass(frozen=True)
class GuardPseudonymizationMessage:
    """One message in a pseudonymization request or result.

    ``message_id`` is the caller's authoritative opaque identifier
    (e.g. the provider message id) — preserved verbatim in the result
    and NEVER sent to the model (the model sees request-local ``M``
    identifiers). ``sender`` is the authoritative preallocated P
    identifier (``P[1-9][0-9]{0,3}``) or the monitored-child marker —
    never a raw JID, phone number or LID (validated before any model
    call). ``timestamp`` is optional caller metadata echoed back
    verbatim — never sent to the model. The message TEXT is sensitive
    content: excluded from representations (``repr=False``) so it can
    never leak through logs, tracebacks or debug dumps.
    """

    message_id: str
    sender: str
    text: str = field(repr=False)
    timestamp: datetime | None = None


@dataclass(frozen=True, repr=False)
class GuardPseudonymizationRequest:
    """The standalone pseudonymization input contract (sensitive:
    repr-suppressed — carries the child's name, roster display names
    and raw message text).

    Received per (monitored child, chat) batch: the monitored child's
    identity (configured name and known aliases — preserved verbatim,
    never replaced, and supplied to the detector through the pinned
    runtime's ``monitored_child_aliases`` input contract), the opaque
    chat scope, new messages with authoritative preallocated P
    identifiers, the trusted-upstream participant roster (P identifier
    → known display names/aliases), up to 10 previously pseudonymized
    context messages (passed through byte-identically, never
    re-transformed) and the UNIFIED identity state of the scope — the
    persistent registry's sender and name key mappings (one P
    namespace; a person mentioned in a previous batch keeps their P
    even when not sending in this one). The request never carries an
    HMAC secret — the service's configured secret is the single key
    authority.
    """

    monitored_child_name: str
    chat_type: str
    scope: str
    new_messages: tuple[GuardPseudonymizationMessage, ...]
    participant_roster: Mapping[str, Sequence[str]] = field(default_factory=dict)
    monitored_child_aliases: tuple[str, ...] = ()
    context_messages: tuple[GuardPseudonymizationMessage, ...] = ()
    identity_state: GuardUnifiedIdentityState | None = None
    # Persisted HISTORICAL alias candidates (alias hash → P labels): the
    # labels of every participant historically associated with a name —
    # loaded from the unified registry, never a plaintext name. Drives
    # deterministic alternative-identity resolution for mentions of
    # inactive participants (and same-name collisions across batches).
    historical_alias_candidates: Mapping[str, Sequence[str]] = field(
        default_factory=dict
    )


@dataclass(frozen=True)
class GuardPseudonymizationResult:
    """The explicit result/failure contract.

    ``status`` is ``ready`` (validated plan applied; the staged
    name-key entities included — the caller MAY commit them through the
    unified registry), ``review_required`` (validated plan applied,
    but coverage gaps or unresolved ambiguous mentions need attention;
    the candidate messages are returned for review only — NEVER
    committed, no staged entities) or ``unresolved`` (no candidate:
    invalid input, invalid/unrepaired plan, provider failure, timeout
    or a child-alias protection refusal). ``auto_resolved_ambiguous``
    counts ambiguous mentions the deterministic resolver settled into
    explicit alternative-identity tokens (never a guessed participant,
    never a new identity for the ambiguity). ``counts`` are the
    deterministic role counts (``alternatives`` counts
    alternative-identity tokens); ``coverage_candidate_count`` counts
    boundary-valid occurrences of already-detected/roster names the
    plan did not classify (candidates, not confirmed misses). Token
    usage is reported when the provider reports it (``None`` = missing
    telemetry, never zero). ``failure_code`` is sanitized — never raw
    content, names or identifiers. Transformed message texts are
    sensitive: representation-suppressed.
    """

    status: Literal["ready", "review_required", "unresolved"]
    service_version: str
    messages: tuple[GuardPseudonymizationMessage, ...] | None = field(
        default=None, repr=False
    )
    staged_entities: Mapping[str, str] | None = None
    counts: Mapping[str, int] = field(default_factory=dict)
    coverage_candidate_count: int = 0
    auto_resolved_ambiguous: int = 0
    calls: int = 0
    input_tokens: int | None = None
    output_tokens: int | None = None
    latency_ms: float = 0.0
    failure_code: str | None = None
    # Partial-pseudonymization telemetry (Phase 2E policy): name
    # uncertainty never blocks; the counts distinguish fully from
    # partially pseudonymized messages without any raw name.
    partial: bool = False
    unresolved_name_mentions: int = 0
    refusal_reasons: Mapping[str, int] = field(default_factory=dict)
    unresolved_by_message: Mapping[str, int] = field(default_factory=dict)
    cached_input_tokens: int | None = None
    cache_write_tokens: int | None = None


class PseudonymizationProvider(Protocol):
    """The provider surface the pinned runtime calls (OpenAIProvider)."""

    async def complete_structured(self, **kwargs: Any) -> Any: ...


@dataclass(frozen=True, repr=False)
class _HmacSecretKey:
    """The dedicated HMAC secret, representation-suppressed.

    The raw key bytes reach the pinned runtime's registry APIs and
    nothing else — never a log line, an error, a trace or an object
    representation (``repr=False`` keeps ``repr(service)``,
    ``repr(vars(service))`` and accidental debug dumps clean).
    """

    value: bytes


class GuardPseudonymizationService:
    """The standalone pseudonymization service.

    One instance per process is sufficient: the pinned runtime shares
    one concurrency semaphore across all batches, so a process-wide
    instance bounds concurrent provider calls. Construct it only when
    pseudonymization is explicitly enabled
    (``GUARD_PSEUDONYMIZATION_MODEL``). ``hmac_secret`` is the SAME
    dedicated ``GUARD_IDENTITY_HMAC_SECRET`` the participant and
    external-entity registries use — the single key authority for
    every fingerprint this service computes or verifies (requests
    never carry secrets).

    ``auto_resolve_ambiguities`` (default on) deterministically
    settles exactly the two ambiguity classes the validated runtime
    defines as safe — an ambiguous mention corroborated as a known
    child alias (preserved verbatim; no text change, and never when a
    roster participant shares the name) and an ambiguous mention
    matching a roster alias that SEVERAL participants share (pseudonymized
    as an external entity, matching the runtime's own guidance; never
    a guessed P identifier). Both resolutions are re-validated by the
    pinned deterministic transform before acceptance; any other
    ambiguity still requires review. No extra model call, no
    raw-data fallback.
    """

    def __init__(
        self,
        provider: PseudonymizationProvider,
        *,
        model: str,
        hmac_secret: bytes,
        timeout_seconds: float = DEFAULT_GUARD_PSEUDONYMIZATION_TIMEOUT_SECONDS,
        max_concurrency: int = DEFAULT_GUARD_PSEUDONYMIZATION_MAX_CONCURRENCY,
        auto_resolve_ambiguities: bool = True,
        context_message_limit: int = MAX_CONTEXT_MESSAGES,
    ) -> None:
        if not 0 <= context_message_limit <= MAX_CONTEXT_MESSAGES:
            raise ValueError("context_message_limit must be between 0 and 10")
        self._context_message_limit = context_message_limit
        if not isinstance(hmac_secret, bytes) or len(hmac_secret) < 32:
            raise ValueError(
                "the pseudonymization service requires the dedicated "
                "GUARD_IDENTITY_HMAC_SECRET (at least 32 bytes)"
            )
        self._detector = IdentityPseudonymizer(
            provider,
            model=model,
            timeout_seconds=timeout_seconds,
            max_concurrency=max_concurrency,
        )
        self._model = model
        self._hmac_secret = _HmacSecretKey(hmac_secret)
        # The verified fingerprint of the configured secret: every
        # loaded/staged registry state must be bound to exactly this
        # key, so the service and both repositories can never
        # disagree on key material.
        self._key_fingerprint = key_verification_fingerprint(hmac_secret)
        self._timeout_seconds = timeout_seconds
        self._max_concurrency = max_concurrency
        self._auto_resolve_ambiguities = auto_resolve_ambiguities

    @property
    def model(self) -> str:
        return self._model

    @property
    def runtime_version(self) -> str:
        return str(IDENTITY_RUNTIME_VERSION)

    async def pseudonymize(
        self, request: GuardPseudonymizationRequest
    ) -> GuardPseudonymizationResult:
        """Pseudonymize one (monitored child, chat) batch.

        Model calls happen with NO database transaction open — the
        caller loads the entity state before and commits the staged
        state after (only on ``ready``).
        """
        started = time.monotonic()

        def result(
            status: Literal["ready", "review_required", "unresolved"],
            *,
            run: IdentityRun | None = None,
            failure_code: str | None = None,
            messages: tuple[GuardPseudonymizationMessage, ...] | None = None,
            staged: Mapping[str, str] | None = None,
            counts: Mapping[str, int] | None = None,
            coverage: int = 0,
            auto_resolved: int = 0,
            partial: bool = False,
            refusals: Mapping[str, int] | None = None,
            unresolved_by_message: Mapping[str, int] | None = None,
        ) -> GuardPseudonymizationResult:
            return GuardPseudonymizationResult(
                status=status,
                service_version=GUARD_PSEUDONYMIZATION_SERVICE_VERSION,
                messages=messages,
                staged_entities=staged,
                counts=counts or {},
                coverage_candidate_count=coverage,
                auto_resolved_ambiguous=auto_resolved,
                calls=(run.calls if run is not None else 0),
                input_tokens=(run.input_tokens if run is not None else None),
                output_tokens=(run.output_tokens if run is not None else None),
                cached_input_tokens=(
                    run.cached_input_tokens if run is not None else None
                ),
                cache_write_tokens=(run.cache_write_tokens if run is not None else None),
                latency_ms=(time.monotonic() - started) * 1000.0,
                failure_code=failure_code,
                partial=partial,
                unresolved_name_mentions=coverage,
                refusal_reasons=refusals or {},
                unresolved_by_message=unresolved_by_message or {},
            )

        # -- 1. Input validation (never a provider call on failure) ----
        failure = self._validate_request(request)
        if failure is not None:
            return result("unresolved", failure_code=failure)
        identity_state = request.identity_state
        assert identity_state is not None
        if len(request.context_messages) > self._context_message_limit:
            request = replace(
                request,
                context_messages=(
                    request.context_messages[-self._context_message_limit :]
                    if self._context_message_limit
                    else ()
                ),
            )

        # -- 2. Build the envelope, roster and package registry ------
        child = request.monitored_child_name
        child_marker = f"{child} (monitored child)"
        context_count = len(request.context_messages)
        envelope_messages = [
            {
                "id": f"M{index}",
                "sender": (
                    child_marker
                    if message.sender == MONITORED_CHILD_SENDER
                    else message.sender
                ),
                "text": message.text,
            }
            for index, message in enumerate(
                (*request.context_messages, *request.new_messages), start=1
            )
        ]
        envelope_context: dict[str, Any] = {
            "chat_type": request.chat_type,
            "monitored_child_name": child,
        }
        if request.monitored_child_aliases:
            # The pinned runtime's supported structured input contract
            # for known child nicknames — trusted corroborating data.
            envelope_context["monitored_child_aliases"] = list(
                request.monitored_child_aliases
            )
        conversation = {
            "context": envelope_context,
            "previous_messages": envelope_messages[:context_count],
            "latest_messages": envelope_messages[context_count:],
        }
        roster = {
            participant: list(aliases)
            for participant, aliases in request.participant_roster.items()
        }
        try:
            # The unified registry state: the caller's persistent sender
            # and name key mappings seed the pinned runtime's ONE label
            # namespace (next_p continues the shared durable sequence).
            # A state loaded under a DIFFERENT secret fails its scope
            # binding here — the single-secret authority guarantees the
            # service and the registry can never diverge.
            fresh = ChatIdentityRegistry(
                key=self._hmac_secret.value, scope=identity_state.scope
            )
            registry = ChatIdentityRegistry(
                key=self._hmac_secret.value,
                scope=identity_state.scope,
                state={
                    "version": str(IDENTITY_RUNTIME_VERSION),
                    "scope_hash": fresh.snapshot()["scope_hash"],
                    "participants": dict(identity_state.sender_keys),
                    "entities": dict(identity_state.name_keys),
                    "next_p": identity_state.next_label,
                },
            )
        except ValueError:
            return result("unresolved", failure_code="registry_state_invalid")

        # -- 3. Run the pinned detector (AI + deterministic plan) -----
        run = await self._detector.pseudonymize(
            conversation,
            roster=roster,
            registry=registry,
            include_plan=True,
        )
        if run.status == "unresolved" or run.conversation is None:
            return result(
                "unresolved", run=run, failure_code=run.failure_code or "unresolved"
            )

        # -- 4. Deterministic child-alias protection (Echo-side) -----
        # The pinned runtime deterministically protects the configured
        # child NAME; known aliases are protected here: a plan that
        # would REPLACE a known child alias (nickname) with a P/E label
        # has those mentions STRIPPED locally (the alias stays verbatim,
        # the validated replacements apply) — a partial outcome under
        # the Phase 2E policy, never a block.
        stripped = self._strip_child_alias_replacements(run.plan, request)
        if stripped is not None:
            try:
                application = _apply_identity_plan(
                    conversation,
                    stripped,
                    roster=roster,
                    registry=registry,
                    historical_alias_candidates=request.historical_alias_candidates
                    or None,
                )
                run = replace(
                    run,
                    conversation=application.conversation,
                    counts=application.counts,
                    coverage_candidates=application.unresolved_positions,
                    registry_state=application.registry_state,
                    partial=True,
                    refusals=dict(application.refusals),
                )
                plan = stripped
            except (IdentityPlanError, ValueError, TypeError, KeyError):
                # The stripped plan is structurally worse: keep the
                # runtime's own application (its per-mention guard
                # already refuses child-name replacements locally).
                pass

        # -- 5. Deterministic ambiguity amendment (no model call) ------
        # Ambiguous mentions (and other_person mentions whose surface
        # matches SEVERAL roster participants) with a supported
        # candidate set become explicit alternative-identity tokens
        # (monitored_child/P3, P1/P3): preserved uncertainty between
        # KNOWN candidates — never a new identity for the ambiguity,
        # never a guessed resolution, never an invented candidate.
        plan = run.plan
        auto_resolved = 0
        if self._auto_resolve_ambiguities and plan is not None:
            amended = self._amend_ambiguous_mentions(plan, request, registry)
            if amended is not None:
                try:
                    amended_application = _apply_identity_plan(
                        conversation,
                        amended,
                        roster=roster,
                        registry=registry,
                        historical_alias_candidates=request.historical_alias_candidates
                        or None,
                    )
                    if self._plan_replaces_child_alias(amended, request):
                        raise IdentityPlanError("child alias protection")
                    # Count only conversions that SURVIVED the deterministic
                    # validation (a refused amendment is not a resolution):
                    # the application-count deltas of alternatives and
                    # monitored_child conversions.
                    auto_resolved = max(
                        0,
                        amended_application.counts.get("alternatives", 0)
                        - run.counts.get("alternatives", 0),
                    ) + max(
                        0,
                        amended_application.counts.get("monitored_child", 0)
                        - run.counts.get("monitored_child", 0),
                    )
                    # Partial pseudonymization: the amended application is
                    # always ready (name uncertainty never blocks).
                    run = replace(
                        run,
                        status="ready",
                        conversation=amended_application.conversation,
                        counts=amended_application.counts,
                        coverage_candidates=amended_application.unresolved_positions,
                        registry_state=amended_application.registry_state,
                        partial=bool(amended_application.refusals)
                        or bool(amended_application.unresolved_positions)
                        or bool(amended_application.counts.get("ambiguous")),
                        refusals=dict(amended_application.refusals),
                    )
                    plan = amended
                except (IdentityPlanError, ValueError, TypeError, KeyError):
                    # The amended plan failed the deterministic
                    # validation: keep the ORIGINAL candidate — never a
                    # downgraded fallback.
                    auto_resolved = 0

        # -- 6. Staged identity entities ------------------------------
        # The runtime's staged entity map (name keys → unified P labels).
        # The caller diffs it against the loaded state and commits the
        # new keys through the unified registry (append-only).
        staged_entities: Mapping[str, str] | None = None
        if run.registry_state is not None:
            staged_entities = dict(run.registry_state.get("entities", {}))

        # -- 7. Map the transform back onto the caller's messages ----
        output = run.conversation
        if (
            output["previous_messages"] != conversation["previous_messages"]
            or output["context"] != conversation["context"]
        ):
            # Immutable previously-pseudonymized context changed — the
            # package guarantees this; the service enforces its own
            # contract anyway.
            return result(
                "unresolved", run=run, failure_code="immutable_context_violation"
            )
        transformed = output["latest_messages"]
        if len(transformed) != len(request.new_messages):
            return result(
                "unresolved", run=run, failure_code="output_contract_violation"
            )
        messages: list[GuardPseudonymizationMessage] = []
        for index, (original, out) in enumerate(
            zip(request.new_messages, transformed, strict=True)
        ):
            expected_sender = (
                child_marker
                if original.sender == MONITORED_CHILD_SENDER
                else original.sender
            )
            if (
                out["sender"] != expected_sender
                or out["id"] != f"M{context_count + index + 1}"
            ):
                return result(
                    "unresolved", run=run, failure_code="output_contract_violation"
                )
            messages.append(
                GuardPseudonymizationMessage(
                    message_id=original.message_id,
                    sender=original.sender,
                    text=out["text"],
                    timestamp=original.timestamp,
                )
            )
        # Partial pseudonymization: a validated run is ALWAYS ready
        # (the runtime refuses name-class failures locally; unresolved
        # returned earlier). The staged entities commit with the
        # messages either way — name-key staging is deterministic and
        # idempotent, so a retry re-derives identical labels.
        unresolved_by_message: dict[str, int] = {}
        for local_id, _start, _end in run.coverage_candidates:
            index = int(local_id[1:]) - 1
            if index >= context_count:
                caller = request.new_messages[index - context_count]
                unresolved_by_message[caller.message_id] = (
                    unresolved_by_message.get(caller.message_id, 0) + 1
                )
        return result(
            "ready",
            run=run,
            messages=tuple(messages),
            staged=staged_entities,
            counts=dict(run.counts),
            coverage=len(run.coverage_candidates),
            auto_resolved=auto_resolved,
            partial=bool(run.partial),
            refusals=dict(getattr(run, "refusals", {}) or {}),
            unresolved_by_message=unresolved_by_message,
        )

    # -- internal helpers ------------------------------------------------

    def _validate_request(self, request: GuardPseudonymizationRequest) -> str | None:
        """Validate the input contract; a sanitized failure code or None."""
        child = request.monitored_child_name
        if not isinstance(child, str) or not child.strip() or len(child) > 128:
            return "invalid_input"
        if _IDENTIFIER_SHAPED.fullmatch(child):
            return "invalid_input"
        if request.chat_type not in CHAT_TYPES:
            return "invalid_input"
        scope = request.scope
        if not isinstance(scope, str) or not scope.strip() or len(scope) > 1024:
            return "invalid_input"
        if not request.new_messages or len(request.new_messages) > MAX_NEW_MESSAGES:
            return "invalid_input"
        context = request.context_messages
        if len(context) > MAX_CONTEXT_MESSAGES:
            return "invalid_input"
        if len(request.monitored_child_aliases) > MAX_CHILD_ALIASES:
            return "invalid_input"
        for alias in request.monitored_child_aliases:
            # Known child aliases follow the pinned runtime's envelope
            # contract: name-shaped, and never the configured name
            # itself (it is already authoritative).
            if not _is_name_shaped(alias, child) or alias == child:
                return "invalid_input"
        seen_ids: set[str] = set()
        for message in (*context, *request.new_messages):
            if not isinstance(message, GuardPseudonymizationMessage):
                return "invalid_input"
            if (
                not isinstance(message.message_id, str)
                or not message.message_id.strip()
                or len(message.message_id) > 256
                or message.message_id in seen_ids
            ):
                return "invalid_input"
            seen_ids.add(message.message_id)
            if message.sender != MONITORED_CHILD_SENDER and not (
                isinstance(message.sender, str)
                and PARTICIPANT_ID_PATTERN.fullmatch(message.sender)
            ):
                # Never send raw phone numbers, JIDs or LIDs to the
                # model — only preallocated P identifiers pass.
                return "invalid_input"
            if not isinstance(message.text, str):
                return "invalid_input"
        roster = request.participant_roster
        if not isinstance(roster, Mapping):
            return "invalid_input"
        for participant, aliases in roster.items():
            if not isinstance(participant, str) or not (
                PARTICIPANT_ID_PATTERN.fullmatch(participant)
            ):
                return "invalid_input"
            if not isinstance(aliases, Sequence) or isinstance(aliases, str):
                return "invalid_input"
            if not aliases:
                return "invalid_input"
            for alias in aliases:
                if not _is_name_shaped(alias, None):
                    # Identifier-shaped values (phone numbers, JID/LID
                    # shapes) are never display names — refused before
                    # any model call. A roster alias MAY equal the
                    # configured child name (the validated same-name
                    # collision case — the deterministic layer keeps it
                    # ambiguous).
                    return "invalid_input"
        if len(json.dumps(dict(roster), ensure_ascii=False)) > MAX_ROSTER_BYTES:
            return "invalid_input"
        state = request.identity_state
        if not isinstance(state, GuardUnifiedIdentityState):
            return "invalid_input"
        if state.scope != scope:
            return "invalid_input"
        if state.key_fingerprint and state.key_fingerprint != self._key_fingerprint:
            # The loaded state is bound to a different verified HMAC
            # key than this service's configured secret — refused
            # BEFORE any model call (the repository that loaded it
            # disagrees with this service on key material).
            return "registry_key_mismatch"
        if state.runtime_version and state.runtime_version != str(
            IDENTITY_RUNTIME_VERSION
        ):
            return "registry_runtime_mismatch"
        for label in (
            *state.sender_keys.values(),
            *state.name_keys.values(),
            *(l for ls in state.collision_keys.values() for l in ls),
        ):
            if not PARTICIPANT_ID_PATTERN.fullmatch(label):
                return "invalid_input"
        historical = request.historical_alias_candidates
        if not isinstance(historical, Mapping):
            return "invalid_input"
        for labels in historical.values():
            if not isinstance(labels, Sequence) or isinstance(labels, str):
                return "invalid_input"
            for label in labels:
                if not isinstance(label, str) or not (
                    PARTICIPANT_ID_PATTERN.fullmatch(label)
                ):
                    return "invalid_input"
        return None

    def _child_words(self, request: GuardPseudonymizationRequest) -> set[str]:
        """The normalized child name and known-alias surface words."""
        words = set()
        for alias in (request.monitored_child_name, *request.monitored_child_aliases):
            normalized = _normalized(alias)
            words.add(normalized)
            words.update(normalized.split())
        return words

    def _plan_replaces_child_alias(
        self, plan: Any, request: GuardPseudonymizationRequest
    ) -> bool:
        """Whether the plan would replace a known child alias.

        Uses the pinned runtime's own surface-matching semantics
        (exact normalization, expressive elongation, attached Hebrew
        prepositions) — imported from the immutable commit-pinned
        package, so it can never drift from the transform it guards.
        Surfaces never leave this check (no logging, no telemetry).
        """
        if not request.monitored_child_aliases:
            return False
        alias_words = self._child_words(request)
        alias_words.discard(_normalized(request.monitored_child_name))
        if not alias_words:
            return False
        mentions = getattr(plan, "mentions", None) or []
        for mention in mentions:
            role = getattr(mention, "role", None)
            if role not in ("participant", "other_person"):
                continue
            surface = getattr(mention, "surface", "")
            if _surface_matches_child_variant(surface, alias_words):
                return True
        return False

    def _strip_child_alias_replacements(
        self, plan: Any, request: GuardPseudonymizationRequest
    ) -> IdentityPlan | None:
        """A plan with child-alias-replacing mentions minus those mentions.

        The Phase 2E partial-pseudonymization policy: the runtime's
        per-mention guard already refuses the configured child NAME
        locally; this Echo-side strip extends the same local-refusal
        semantics to known child ALIASES — the mention is dropped (the
        alias stays verbatim) and the plan re-applies without it,
        instead of blocking the whole conversation. Returns ``None``
        when the plan replaces no known child alias.
        """
        if not self._plan_replaces_child_alias(plan, request):
            return None
        alias_words = self._child_words(request)
        alias_words.discard(_normalized(request.monitored_child_name))
        kept = [
            mention
            for mention in plan.mentions
            if not (
                getattr(mention, "role", None) in ("participant", "other_person")
                and _surface_matches_child_variant(
                    getattr(mention, "surface", ""), alias_words
                )
            )
        ]
        return IdentityPlan(mentions=kept)

    def _amend_ambiguous_mentions(
        self,
        plan: IdentityPlan,
        request: GuardPseudonymizationRequest,
        registry: ChatIdentityRegistry | None = None,
    ) -> IdentityPlan | None:
        """Deterministically amend ambiguous mentions (no model call).

        Class 1 — child-alias corroboration: an ambiguous mention
        whose surface matches a known child alias (the pinned runtime's
        matching: exact normalization, expressive elongation, attached
        Hebrew prefixes) while NO roster participant matches the
        surface, resolves to ``monitored_child`` (the mention is
        preserved either way — only the status and counts change;
        same-name collisions with the roster stay ambiguous).

        Class 2 — explicit alternative identities: an ambiguous
        mention, or an ``other_person`` mention whose surface matches
        SEVERAL roster participants, whose deterministic candidate set
        (the runtime's own matchers — roster participants plus the
        monitored child when the surface matches a child name/alias
        word) holds at least two candidates, is amended with explicit
        ``alternatives``: the transform replaces the surface with the
        slash-separated token (``monitored_child/P3``, ``P1/P3``).
        Preserved uncertainty between KNOWN candidates — never a new
        identity for the ambiguity, never a guessed resolution, never
        an invented candidate; a single candidate stays ambiguous
        (review) because resolving it would be a guess.

        Everything else is unchanged (``None``). The amended plan is
        re-validated by the pinned deterministic transform; a failed
        amendment is discarded in favor of the original plan.
        """
        mentions = list(plan.mentions)
        convertible = [
            mention
            for mention in mentions
            if mention.role == "ambiguous"
            or (
                mention.role == "other_person"
                and mention.alternatives is None
                and mention.entity_id is not None
            )
        ]
        if not convertible:
            return None
        child_words = self._child_words(request)
        by_alias = _runtime_roster_names(request.participant_roster)
        participants = set(request.participant_roster) | {
            message.sender
            for message in (*request.context_messages, *request.new_messages)
            if isinstance(message.sender, str)
            and PARTICIPANT_ID_PATTERN.fullmatch(message.sender)
        }
        historical = request.historical_alias_candidates or None
        changed = False
        for index, mention in enumerate(mentions):
            if mention.role == "ambiguous":
                candidates = _runtime_alternative_candidates(
                    mention.surface,
                    by_alias,
                    child_words,
                    participants,
                    registry,
                    historical,
                )
                if candidates == {"monitored_child"}:
                    # Class 1: corroborated child alias, no competing
                    # roster identity — preserve as the monitored child.
                    mentions[index] = mention.model_copy(
                        update={
                            "role": "monitored_child",
                            "entity_id": None,
                            "evidence_message_id": None,
                            "alternatives": None,
                        }
                    )
                    changed = True
                elif len(candidates) >= 2:
                    # Class 2: known competing identities — explicit
                    # alternative-identity token.
                    mentions[index] = mention.model_copy(
                        update={
                            "entity_id": None,
                            "evidence_message_id": None,
                            "alternatives": sorted(candidates),
                        }
                    )
                    changed = True
            elif mention.role == "other_person" and mention.alternatives is None:
                candidates = _runtime_alternative_candidates(
                    mention.surface,
                    by_alias,
                    child_words,
                    participants,
                    registry,
                    historical,
                )
                if len(candidates) >= 2:
                    # The detector treated a shared roster name as an
                    # unidentifiable person; the candidates are known —
                    # represent the ambiguity instead of allocating a
                    # new identity for it.
                    mentions[index] = mention.model_copy(
                        update={
                            "role": "ambiguous",
                            "entity_id": None,
                            "evidence_message_id": None,
                            "alternatives": sorted(candidates),
                        }
                    )
                    changed = True
        if not changed:
            return None
        return IdentityPlan(mentions=mentions)


def _is_name_shaped(alias: object, child: str | None) -> bool:
    """A display-name-shaped value: non-blank, bounded and never
    identifier-shaped (phone numbers and JID/LID shapes are refused
    — raw identifiers never reach the model through the roster or
    alias channel). ``child`` is only checked for the child-alias
    channel (roster aliases may legitimately collide with the child
    name — the validated same-name collision case)."""
    if not isinstance(alias, str) or not alias.strip() or len(alias) > 128:
        return False
    if child is not None and alias == child:
        return False
    return not _IDENTIFIER_SHAPED.fullmatch(alias)


def build_guard_pseudonymization_service(
    client: Any,
    settings: GuardPseudonymizationSettings,
    *,
    api_key: str,
    hmac_secret: bytes,
) -> GuardPseudonymizationService:
    """Build the service on the existing approved provider stack.

    ``client`` must be a PLAIN ``httpx.AsyncClient`` (the caller owns
    its lifecycle) — never a LangSmith-wrapped or SDK client: the
    raw-name detection stage must never send sensitive content to a
    tracing service. The provider is the pinned package's
    ``OpenAIProvider`` (``store: false`` structured-output calls to
    the approved OpenAI endpoint) — the same infrastructure the
    Cognitive Analyzer uses.
    """
    from guardmyteen_ai.providers.openai import OpenAIProvider

    return GuardPseudonymizationService(
        OpenAIProvider(
            client,
            api_key=api_key,
            model=settings.model,
            prompt_caching=settings.prompt_caching,
        ),
        model=settings.model,
        hmac_secret=hmac_secret,
        timeout_seconds=settings.timeout_seconds,
        max_concurrency=settings.max_concurrency,
        context_message_limit=settings.context_message_limit,
    )
