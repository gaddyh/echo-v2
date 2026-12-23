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

Input privacy boundary: never send raw phone numbers, JIDs or LIDs to
the model. Senders are validated P identifiers (or the monitored-child
marker), the chat scope is an opaque token, the roster carries only
display names/aliases from a trusted upstream source, and previously
pseudonymized context messages are passed through byte-identically.

Result contract: explicit statuses ``ready`` / ``review_required`` /
``unresolved``; transformed messages and staged entity state are
returned ONLY when the deterministic transform fully succeeded, and
the staged entity state only on ``ready`` — a ``review_required`` or
``unresolved`` run never commits candidate transformations or entity
state (no raw-data fallback, no partial persistence). Model calls run
OUTSIDE any database transaction: the caller loads registry state
first, calls this service with no transaction open, and commits the
staged state + transformed messages in ONE caller-managed transaction
afterwards (the Phase 2C commit contract). No raw message content,
names or identifiers ever appear in logs, errors or failure codes.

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
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal, Protocol

from guardmyteen_ai.identity_pseudonymizer import (
    VERSION as IDENTITY_RUNTIME_VERSION,
)
from guardmyteen_ai.identity_pseudonymizer import (
    ChatIdentityRegistry,
    IdentityPseudonymizer,
    IdentityRun,
)
from guardmyteen_ai.identity_pseudonymizer import (
    _matches_child_variant as _surface_matches_child_variant,
)
from guardmyteen_ai.pseudonymization import _normalized

from echo_v2.services.guard_conversation import PARTICIPANT_ID_PATTERN
from echo_v2.services.guard_external_entity_registry import (
    GuardExternalEntityStaging,
    GuardExternalEntityState,
    package_external_entity_state,
    staged_external_entity_state,
)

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
GUARD_PSEUDONYMIZATION_SERVICE_VERSION = "2026-12-23.1"

#: The monitored-child sender marker on request messages (mapped to
#: the envelope form ``"<child name> (monitored child)"`` — the exact
#: shape the validated fixtures and WAHA replay harness use).
MONITORED_CHILD_SENDER = "monitored_child"

#: Chat types the pinned runtime's envelope contract accepts.
CHAT_TYPES = ("private", "group", "newsletter")

# Resource bounds — the input contract. The context cap is the Phase 2B
# requirement (up to 10 previously pseudonymized context messages);
# the new-message and total caps mirror the validated WAHA replay
# harness (40 new per chat) and the pinned runtime's envelope bound
# (70 total messages).
MAX_CONTEXT_MESSAGES = 10
MAX_NEW_MESSAGES = 40
MAX_TOTAL_MESSAGES = 70

#: The roster bound the pinned runtime enforces (serialized bytes).
MAX_ROSTER_BYTES = 100_000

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
    verbatim — never sent to the model.
    """

    message_id: str
    sender: str
    text: str
    timestamp: datetime | None = None


@dataclass(frozen=True)
class GuardPseudonymizationRequest:
    """The standalone pseudonymization input contract.

    Received per (monitored child, chat) batch: the monitored child's
    identity (configured name and known aliases — preserved verbatim,
    never replaced), the opaque chat scope, new messages with
    authoritative preallocated P identifiers, the trusted-upstream
    participant roster (P identifier → known display names/aliases),
    up to 10 previously pseudonymized context messages (passed
    through byte-identically, never re-transformed) and the existing
    external-entity registry state for the scope.
    """

    monitored_child_name: str
    chat_type: str
    scope: str
    new_messages: tuple[GuardPseudonymizationMessage, ...]
    hmac_secret: bytes
    participant_roster: Mapping[str, Sequence[str]] = field(default_factory=dict)
    monitored_child_aliases: tuple[str, ...] = ()
    context_messages: tuple[GuardPseudonymizationMessage, ...] = ()
    external_entity_state: GuardExternalEntityState | None = None


@dataclass(frozen=True)
class GuardPseudonymizationResult:
    """The explicit result/failure contract.

    ``status`` is ``ready`` (validated plan applied; staged entity
    state included — the caller MAY commit it), ``review_required``
    (validated plan applied, but coverage gaps or ambiguous mentions
    need human attention; the candidate messages are returned for
    review only — NEVER committed, no staged entity state) or
    ``unresolved`` (no candidate: invalid input, invalid/unrepaired
    plan, provider failure, timeout or a child-alias protection
    refusal). ``counts`` are the deterministic role counts;
    ``coverage_candidate_count`` counts boundary-valid occurrences of
    already-detected/roster names the plan did not classify
    (candidates, not confirmed misses). Token usage is reported when
    the provider reports it (``None`` = missing telemetry, never
    zero). ``failure_code`` is sanitized — never raw content, names or
    identifiers.
    """

    status: Literal["ready", "review_required", "unresolved"]
    service_version: str
    messages: tuple[GuardPseudonymizationMessage, ...] | None = None
    staged_entity_state: GuardExternalEntityStaging | None = None
    counts: Mapping[str, int] = field(default_factory=dict)
    coverage_candidate_count: int = 0
    calls: int = 0
    input_tokens: int | None = None
    output_tokens: int | None = None
    latency_ms: float = 0.0
    failure_code: str | None = None


class PseudonymizationProvider(Protocol):
    """The provider surface the pinned runtime calls (OpenAIProvider)."""

    async def complete_structured(self, **kwargs: Any) -> Any: ...


class GuardPseudonymizationService:
    """The standalone pseudonymization service.

    One instance per process is sufficient: the pinned runtime shares
    one concurrency semaphore across all batches, so a process-wide
    instance bounds concurrent provider calls. Construct it only when
    pseudonymization is explicitly enabled
    (``GUARD_PSEUDONYMIZATION_MODEL``). ``hmac_secret`` is the SAME
    dedicated ``GUARD_IDENTITY_HMAC_SECRET`` the participant and
    external-entity registries use (the entity state and its scope
    fingerprint are keyed by it).
    """

    def __init__(
        self,
        provider: PseudonymizationProvider,
        *,
        model: str,
        hmac_secret: bytes,
        timeout_seconds: float = DEFAULT_GUARD_PSEUDONYMIZATION_TIMEOUT_SECONDS,
        max_concurrency: int = DEFAULT_GUARD_PSEUDONYMIZATION_MAX_CONCURRENCY,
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
        self._hmac_secret = hmac_secret
        self._timeout_seconds = timeout_seconds
        self._max_concurrency = max_concurrency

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
        ) -> GuardPseudonymizationResult:
            return GuardPseudonymizationResult(
                status=status,
                service_version=GUARD_PSEUDONYMIZATION_SERVICE_VERSION,
                messages=messages,
                staged_entity_state=staged,
                counts=counts or {},
                coverage_candidate_count=coverage,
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
        conversation = {
            "context": {"chat_type": request.chat_type, "monitored_child_name": child},
            "previous_messages": envelope_messages[:context_count],
            "latest_messages": envelope_messages[context_count:],
        }
        roster = {
            participant: list(aliases)
            for participant, aliases in request.participant_roster.items()
        }
        try:
            package_state = package_external_entity_state(
                request.hmac_secret, entity_state
            )
            registry = ChatIdentityRegistry(
                key=request.hmac_secret,
                scope=entity_state.scope,
                state=package_state,
            )
        except ValueError:
            # Sanitized: package errors never embed content.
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
        # would REPLACE a known child alias (nickname) with a P/E
        # label is refused — no candidate, conservative, sanitized.
        if self._plan_replaces_child_alias(run.plan, request):
            return result("unresolved", run=run, failure_code="child_alias_protection")

        # -- 5. Staged entity state ----------------------------------
        try:
            staged = staged_external_entity_state(entity_state, run.registry_state)
        except ValueError:
            return result("unresolved", run=run, failure_code="registry_state_invalid")

        # -- 6. Map the transform back onto the caller's messages ----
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
        )

    # -- internal helpers ------------------------------------------------

    def _validate_request(self, request: GuardPseudonymizationRequest) -> str | None:
        """Validate the input contract; a sanitized failure code or None."""
        child = request.monitored_child_name
        if not isinstance(child, str) or not child.strip() or len(child) > 128:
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
        if len(context) + len(request.new_messages) > MAX_TOTAL_MESSAGES:
            return "invalid_input"
        if not isinstance(request.hmac_secret, bytes) or len(request.hmac_secret) < 32:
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
                if not isinstance(alias, str) or not alias.strip() or len(alias) > 128:
                    return "invalid_input"
        if len(json.dumps(dict(roster), ensure_ascii=False)) > MAX_ROSTER_BYTES:
            return "invalid_input"
        for alias in request.monitored_child_aliases:
            if not isinstance(alias, str) or not alias.strip() or len(alias) > 128:
                return "invalid_input"
        state = request.external_entity_state
        if not isinstance(state, GuardExternalEntityState):
            return "invalid_input"
        if state.scope != scope:
            return "invalid_input"
        if state.runtime_version and state.runtime_version != str(
            IDENTITY_RUNTIME_VERSION
        ):
            return "registry_runtime_mismatch"
        return None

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
        alias_words: set[str] = set()
        for alias in request.monitored_child_aliases:
            normalized = _normalized(alias)
            alias_words.add(normalized)
            alias_words.update(normalized.split())
        mentions = getattr(plan, "mentions", None) or []
        for mention in mentions:
            role = getattr(mention, "role", None)
            if role not in ("participant", "other_person"):
                continue
            surface = getattr(mention, "surface", "")
            if _surface_matches_child_variant(surface, alias_words):
                return True
        return False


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
