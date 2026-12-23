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
- External entities (named non-participants) receive durable E labels
  staged through the external-entity registry state supplied with the
  request (see ``guard_external_entity_registry.py``): consistent
  across batches, restarts and days — no rotation.

HMAC secret authority (single source): the service is constructed
with the dedicated ``GUARD_IDENTITY_HMAC_SECRET`` and uses it
EXCLUSIVELY — the request never carries a secret, so the service and
both registries (participant + external-entity) can never diverge on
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
    _alias_matches,
)
from guardmyteen_ai.identity_pseudonymizer import (
    _matches_child_variant as _surface_matches_child_variant,
)
from guardmyteen_ai.identity_pseudonymizer import (
    apply_identity_plan as _apply_identity_plan,
)
from guardmyteen_ai.pseudonymization import _normalized

from echo_v2.services.guard_conversation import PARTICIPANT_ID_PATTERN
from echo_v2.services.guard_external_entity_registry import (
    GuardExternalEntityStaging,
    GuardExternalEntityState,
    package_external_entity_state,
    staged_external_entity_state,
)
from echo_v2.services.guard_identity_registry import key_verification_fingerprint

__all__ = [
    "DEFAULT_GUARD_PSEUDONYMIZATION_MAX_CONCURRENCY",
    "DEFAULT_GUARD_PSEUDONYMIZATION_TIMEOUT_SECONDS",
    "GUARD_PSEUDONYMIZATION_MAX_CONCURRENCY_ENV",
    "GUARD_PSEUDONYMIZATION_MODEL_ENV",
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
GUARD_PSEUDONYMIZATION_SERVICE_VERSION = "2026-12-23.2"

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
    return GuardPseudonymizationSettings(
        model=model, timeout_seconds=timeout_seconds, max_concurrency=max_concurrency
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
    re-transformed) and the existing external-entity registry state
    for the scope. The request never carries an HMAC secret — the
    service's configured secret is the single key authority.
    """

    monitored_child_name: str
    chat_type: str
    scope: str
    new_messages: tuple[GuardPseudonymizationMessage, ...]
    participant_roster: Mapping[str, Sequence[str]] = field(default_factory=dict)
    monitored_child_aliases: tuple[str, ...] = ()
    context_messages: tuple[GuardPseudonymizationMessage, ...] = ()
    external_entity_state: GuardExternalEntityState | None = None


@dataclass(frozen=True)
class GuardPseudonymizationResult:
    """The explicit result/failure contract.

    ``status`` is ``ready`` (validated plan applied; staged entity
    state included — the caller MAY commit it), ``review_required``
    (validated plan applied, but coverage gaps or unresolved ambiguous
    mentions need attention; the candidate messages are returned for
    review only — NEVER committed, no staged entity state) or
    ``unresolved`` (no candidate: invalid input, invalid/unrepaired
    plan, provider failure, timeout or a child-alias protection
    refusal). ``auto_resolved_ambiguous`` counts ambiguous mentions
    the deterministic resolver settled (child-alias corroboration or
    same-name participant collisions — never a guessed participant).
    ``counts`` are the deterministic role counts;
    ``coverage_candidate_count`` counts boundary-valid occurrences of
    already-detected/roster names the plan did not classify
    (candidates, not confirmed misses). Token usage is reported when
    the provider reports it (``None`` = missing telemetry, never
    zero). ``failure_code`` is sanitized — never raw content, names or
    identifiers. Transformed message texts are sensitive:
    representation-suppressed.
    """

    status: Literal["ready", "review_required", "unresolved"]
    service_version: str
    messages: tuple[GuardPseudonymizationMessage, ...] | None = field(
        default=None, repr=False
    )
    staged_entity_state: GuardExternalEntityStaging | None = None
    counts: Mapping[str, int] = field(default_factory=dict)
    coverage_candidate_count: int = 0
    auto_resolved_ambiguous: int = 0
    calls: int = 0
    input_tokens: int | None = None
    output_tokens: int | None = None
    latency_ms: float = 0.0
    failure_code: str | None = None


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
    ) -> None:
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
            staged: GuardExternalEntityStaging | None = None,
            counts: Mapping[str, int] | None = None,
            coverage: int = 0,
            auto_resolved: int = 0,
        ) -> GuardPseudonymizationResult:
            return GuardPseudonymizationResult(
                status=status,
                service_version=GUARD_PSEUDONYMIZATION_SERVICE_VERSION,
                messages=messages,
                staged_entity_state=staged,
                counts=counts or {},
                coverage_candidate_count=coverage,
                auto_resolved_ambiguous=auto_resolved,
                calls=(run.calls if run is not None else 0),
                input_tokens=(run.input_tokens if run is not None else None),
                output_tokens=(run.output_tokens if run is not None else None),
                latency_ms=(time.monotonic() - started) * 1000.0,
                failure_code=failure_code,
            )

        # -- 1. Input validation (never a provider call on failure) ----
        failure = self._validate_request(request)
        if failure is not None:
            return result("unresolved", failure_code=failure)
        entity_state = request.external_entity_state
        assert entity_state is not None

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
            package_state = package_external_entity_state(
                self._hmac_secret.value, entity_state
            )
            registry = ChatIdentityRegistry(
                key=self._hmac_secret.value,
                scope=entity_state.scope,
                state=package_state,
            )
        except ValueError:
            # Sanitized: package errors never embed content. A state
            # loaded under a DIFFERENT secret fails its scope binding
            # here — the single-secret authority guarantees the
            # service and both registries can never diverge.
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
        # is refused — no candidate, conservative, sanitized.
        if self._plan_replaces_child_alias(run.plan, request):
            return result("unresolved", run=run, failure_code="child_alias_protection")

        # -- 5. Deterministic ambiguity resolution (no model call) ----
        plan = run.plan
        auto_resolved = 0
        if run.status == "review_required" and self._auto_resolve_ambiguities:
            resolved = self._resolve_ambiguous_mentions(plan, request)
            if resolved is not None:
                try:
                    (
                        resolved_output,
                        resolved_counts,
                        resolved_gaps,
                        resolved_state,
                    ) = _apply_identity_plan(
                        conversation, resolved, roster=roster, registry=registry
                    )
                    if self._plan_replaces_child_alias(resolved, request):
                        raise IdentityPlanError("child alias protection")
                    auto_resolved = sum(
                        1
                        for before, after in zip(plan.mentions, resolved.mentions)
                        if before.role == "ambiguous" and after.role != "ambiguous"
                    )
                    run = replace(
                        run,
                        status=(
                            "review_required"
                            if resolved_gaps or resolved_counts.get("ambiguous")
                            else "ready"
                        ),
                        conversation=resolved_output,
                        counts=resolved_counts,
                        coverage_candidates=resolved_gaps,
                        registry_state=resolved_state,
                    )
                    plan = resolved
                except (IdentityPlanError, ValueError, TypeError, KeyError):
                    # The amended plan failed the deterministic
                    # validation: keep the ORIGINAL review-required
                    # candidate — never a downgraded fallback.
                    auto_resolved = 0

        # -- 6. Staged entity state ----------------------------------
        try:
            staged = staged_external_entity_state(entity_state, run.registry_state)
        except ValueError:
            return result("unresolved", run=run, failure_code="registry_state_invalid")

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
        status: Literal["ready", "review_required"] = (
            "ready" if run.status == "ready" else "review_required"
        )
        # The staged entity state is returned ONLY on ready: a
        # review_required run must never commit entity state (the
        # batch is re-run after review; re-staging from unchanged
        # durable state is deterministic).
        return result(
            status,
            run=run,
            messages=tuple(messages),
            staged=staged if status == "ready" else None,
            counts=dict(run.counts),
            coverage=len(run.coverage_candidates),
            auto_resolved=auto_resolved,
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
        state = request.external_entity_state
        if not isinstance(state, GuardExternalEntityState):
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

    def _resolve_ambiguous_mentions(
        self, plan: IdentityPlan, request: GuardPseudonymizationRequest
    ) -> IdentityPlan | None:
        """Deterministically settle the two SAFE ambiguity classes.

        Class 1 — child-alias corroboration: an ambiguous mention
        whose surface matches a known child alias (the pinned
        runtime's matching: exact normalization, expressive
        elongation, attached Hebrew prefixes) while NO roster
        participant matches the surface, resolves to
        ``monitored_child`` (the mention is preserved either way —
        only the status and counts change; same-name collisions with
        the roster stay ambiguous).

        Class 2 — same-name participant collision: an ambiguous
        mention whose surface matches SEVERAL roster participants
        (never uniquely one) resolves to ``other_person`` with a fresh
        local entity id — the pinned runtime's own guidance for an
        unidentifiable participant (never a guessed P identifier).

        Everything else returns ``None`` (unchanged — still requires
        review). The amended plan is re-validated by the pinned
        deterministic transform by the caller; a failed amendment is
        discarded in favor of the original plan.
        """
        mentions = list(plan.mentions)
        if not any(mention.role == "ambiguous" for mention in mentions):
            return None
        child_words = self._child_words(request)
        by_alias: dict[str, set[str]] = {}
        for participant, aliases in request.participant_roster.items():
            for alias in aliases:
                by_alias.setdefault(_normalized(alias), set()).add(participant)

        def matching_participants(surface: str) -> set[str]:
            return {
                participant
                for alias, participants in by_alias.items()
                if _alias_matches(surface, alias)
                for participant in participants
            }

        next_local_entity = 1 + max(
            (
                int(mention.entity_id[1:])
                for mention in mentions
                if mention.role == "other_person" and mention.entity_id
            ),
            default=0,
        )
        changed = False
        for index, mention in enumerate(mentions):
            if mention.role != "ambiguous":
                continue
            participants = matching_participants(mention.surface)
            if not participants and _surface_matches_child_variant(
                mention.surface, child_words
            ):
                # Class 1: corroborated child alias, no competing
                # roster identity — preserve as the monitored child.
                mentions[index] = mention.model_copy(
                    update={
                        "role": "monitored_child",
                        "entity_id": None,
                        "evidence_message_id": None,
                    }
                )
                changed = True
            elif len(participants) > 1:
                # Class 2: a roster alias several participants share —
                # an unidentifiable person, never a guessed P link.
                mentions[index] = mention.model_copy(
                    update={
                        "role": "other_person",
                        "entity_id": f"E{next_local_entity}",
                        "evidence_message_id": None,
                    }
                )
                next_local_entity += 1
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
        OpenAIProvider(client, api_key=api_key, model=settings.model),
        model=settings.model,
        hmac_secret=hmac_secret,
        timeout_seconds=settings.timeout_seconds,
        max_concurrency=settings.max_concurrency,
    )
