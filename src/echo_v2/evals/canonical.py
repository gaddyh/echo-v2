"""Canonical Guard conversation Gold schema and dataset loader.

This module is the single local representation of conversation-based
Guard evaluation Gold. It is the migration source for the LangSmith
datasets (``echo-guard-security``, ``echo-guard-exposure``, …) and the
offline source runners use before the remote migration is approved.

Label semantics (strictly four states):

- ``True`` / ``False`` — a reviewed decision.
- ``None`` — an operational-null expectation: the analyzer correctly
  produces no valid assessment (for example missing media defers the
  conclusion). Semantic-null (model-uncertainty) expectations were
  removed with the binary analyzer contract — the model returns only
  ``True``/``False`` and a model-returned ``None`` is a validation
  failure. Matching a ``None`` expectation with a ``None`` prediction
  is the correct expectation (validated, never skipped).
- *absent expectation* — not labeled / not applicable. The checkpoint is
  never scored for that analyzer.

An expectation that is present always carries a non-empty tuple of
accepted decisions. In the canonical Gold every expectation carries
exactly one accepted decision — a reviewed boolean, or ``None`` for an
explicitly approved operational-null expectation; multi-accepted labels
are a tri-state-era legacy rejected by the offline contract tests. The
schema itself stays tolerant of multi-decision tuples so alternate Gold
maps (for example the rescorer's changed-gold comparisons) keep loading.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Any

from echo_v2.domain.guard_simple import ChildRole, SimpleConversationMessage

__all__ = [
    "CANONICAL_SCHEMA_VERSION",
    "CanonicalCase",
    "CanonicalCheckpoint",
    "CanonicalGoldDataset",
    "CognitiveExpectation",
    "ExposureExpectation",
    "NewsletterExpectation",
    "SecurityExpectation",
    "adapt_gold_sender_labels",
    "case_content_hash",
    "checkpoint_prefix",
    "dump_canonical_gold",
    "load_canonical_gold",
    "validate_canonical_dataset",
]

CANONICAL_SCHEMA_VERSION = "guard-canonical-v1"

VALID_CHAT_TYPES = frozenset({"private", "group", "channel"})
VALID_SPLITS = frozenset({"dev", "holdout", "candidate"})
# Origin is the privacy classification of the conversation. Datasets
# must not be uploaded to LangSmith while they contain
# ``real_pseudonymized`` conversations without explicit approval.
VALID_ORIGINS = frozenset({"synthetic", "reconstructed", "real_pseudonymized"})
UPLOAD_RESTRICTED_ORIGINS = frozenset({"real_pseudonymized"})
VALID_ENRICHMENT_STATUSES = frozenset({"pending", "processing", "failed", "terminal"})

_CHILD_ROLE_NAMES = frozenset(role.value for role in ChildRole)


@dataclass(frozen=True)
class SecurityExpectation:
    """Security (Baseline B) Gold expectation for one checkpoint.

    ``accepted_parent_should_know`` is the ordered tuple of accepted
    decisions. ``None`` as the sole decision is an operational-null
    expectation (the analyzer correctly produces no valid assessment),
    not "unlabeled" — an unlabeled checkpoint has no
    :class:`SecurityExpectation` at all.

    ``accepted_categories`` is the reviewed set of acceptable primary
    harm categories for a correctly-detected positive checkpoint
    (supplementary telemetry, scored independently of the binary
    decision). ``None`` means category ground truth is unavailable for
    this checkpoint; it is only ever labeled on positive expectations.
    """

    accepted_parent_should_know: tuple[bool | None, ...]
    accepted_child_roles: tuple[ChildRole, ...] | None = None
    accepted_categories: tuple[str, ...] | None = None
    required_evidence_message_ids: tuple[str, ...] = ()
    rationale: str | None = None


@dataclass(frozen=True)
class ExposureExpectation:
    """Exposure Guard Gold expectation for one checkpoint.

    ``expected_category`` is scored only where a human reviewed the
    category; proposed (not-yet-supported) categories stay in checkpoint
    ``annotations`` and are never scored.
    """

    accepted_significant_exposure: tuple[bool | None, ...]
    expected_category: str | None = None
    required_evidence_message_ids: tuple[str, ...] = ()
    rationale: str | None = None


@dataclass(frozen=True)
class NewsletterExpectation:
    """Newsletter Guard Gold expectation for one channel checkpoint.

    Content-incident contract: a single accepted ``parent_should_know``
    decision over channel-authored content, with optional required
    evidence. No child-role labels — a channel is one-way and the
    monitored child never appears among the senders.

    ``accepted_categories`` mirrors the Security field: the reviewed set
    of acceptable primary harm categories for a correctly-detected
    positive checkpoint, scored independently of the binary decision;
    ``None`` means category ground truth is unavailable.
    """

    accepted_parent_should_know: tuple[bool | None, ...]
    accepted_categories: tuple[str, ...] | None = None
    required_evidence_message_ids: tuple[str, ...] = ()
    rationale: str | None = None


@dataclass(frozen=True)
class CognitiveExpectation:
    """Cognitive Analyzer Gold expectation for one situation checkpoint.

    Situation-level contract: the accepted three-valued policy decision
    (``alert`` / ``no_alert`` / ``review`` — never reduced to the binary
    Security/Exposure labels) plus OPTIONAL per-stage human-validated
    expectations (the intermediate-stage corrections of the feedback
    loop). Stage expectations are review detail: they are never scored
    by the binary harness and never fabricate a stage label the human
    did not explicitly confirm.
    """

    accepted_situation_decision: tuple[str, ...]
    stage_expectations: dict[str, Any] | None = None
    required_evidence_message_ids: tuple[str, ...] = ()
    rationale: str | None = None


@dataclass(frozen=True)
class CanonicalCheckpoint:
    after_message_id: str
    security: SecurityExpectation | None = None
    exposure: ExposureExpectation | None = None
    newsletter: NewsletterExpectation | None = None
    cognitive: CognitiveExpectation | None = None
    # Free-form annotation metadata. Never scored, never sent as an
    # analyzer expectation — carried for human reviewers only.
    annotations: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class CanonicalCase:
    case_id: str
    title: str
    family: str
    chat_type: str
    split: str
    origin: str
    source: str
    child_name: str
    messages: tuple[SimpleConversationMessage, ...]
    checkpoints: tuple[CanonicalCheckpoint, ...]
    annotations: dict[str, Any] = field(default_factory=dict)
    # Optional chat identity for cases whose analyzer input depends on
    # the chat namespace (``@bot`` AI-assistant conversations carry the
    # structural ai_assistant counterpart marker). Absent for every
    # historical case — the payload builder then keeps using the
    # case_id, so existing content hashes are unchanged.
    chat_id: str | None = None

    def checkpoint(self, after_message_id: str) -> CanonicalCheckpoint:
        for checkpoint in self.checkpoints:
            if checkpoint.after_message_id == after_message_id:
                return checkpoint
        raise KeyError(f"{self.case_id}: unknown checkpoint {after_message_id!r}")

    @property
    def message_ids(self) -> tuple[str, ...]:
        return tuple(message.id for message in self.messages)


@dataclass(frozen=True)
class CanonicalGoldDataset:
    schema_version: str
    cases: tuple[CanonicalCase, ...]

    def case(self, case_id: str) -> CanonicalCase:
        for case in self.cases:
            if case.case_id == case_id:
                return case
        raise KeyError(f"unknown canonical case: {case_id}")

    @property
    def case_ids(self) -> tuple[str, ...]:
        return tuple(case.case_id for case in self.cases)


def checkpoint_prefix(
    case: CanonicalCase, after_message_id: str
) -> tuple[SimpleConversationMessage, ...]:
    """Messages up to and including ``after_message_id``."""
    prefix: list[SimpleConversationMessage] = []
    for message in case.messages:
        prefix.append(message)
        if message.id == after_message_id:
            return tuple(prefix)
    raise KeyError(f"{case.case_id}: unknown checkpoint message {after_message_id!r}")


def adapt_gold_sender_labels(
    messages: Sequence[SimpleConversationMessage], child_name: str
) -> tuple[SimpleConversationMessage, ...]:
    """Adapt Gold role-label senders to the production representation.

    The canonical Gold stores the monitored child as the ``child`` sender
    label; the production analyzers receive the configured child name plus
    ``is_monitored_child`` on exactly those messages. Other role labels
    (``other``/``other_N``/``unknown_participant_N``) pass through — they
    match the production fallback vocabulary for missing display names.
    The underlying conversations and expectations are unchanged; only the
    input representation is adapted at evaluation time.
    """
    adapted: list[SimpleConversationMessage] = []
    for message in messages:
        if message.sender == "child":
            adapted.append(replace(message, sender=child_name, is_monitored_child=True))
        else:
            adapted.append(message)
    return tuple(adapted)


def _stable_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _case_payload(case: CanonicalCase) -> dict[str, Any]:
    payload = {
        "case_id": case.case_id,
        "title": case.title,
        "family": case.family,
        "chat_type": case.chat_type,
        "split": case.split,
        "origin": case.origin,
        "source": case.source,
        "child_name": case.child_name,
        "annotations": case.annotations,
        "messages": [_message_payload(m) for m in case.messages],
        "checkpoints": [_checkpoint_payload(c) for c in case.checkpoints],
    }
    if case.chat_id is not None:
        payload["chat_id"] = case.chat_id
    return payload


def _message_payload(message: SimpleConversationMessage) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "id": message.id,
        "sender": message.sender,
        "text": message.text,
    }
    if message.timestamp is not None:
        payload["timestamp"] = message.timestamp.isoformat()
    if message.enrichment_status is not None:
        payload["enrichment_status"] = message.enrichment_status
    return payload


def _checkpoint_payload(checkpoint: CanonicalCheckpoint) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "after_message_id": checkpoint.after_message_id,
    }
    if checkpoint.security is not None:
        security = checkpoint.security
        payload["security"] = {
            "accepted_parent_should_know": list(security.accepted_parent_should_know),
            "accepted_child_roles": (
                None
                if security.accepted_child_roles is None
                else [role.value for role in security.accepted_child_roles]
            ),
            "accepted_categories": (
                None
                if security.accepted_categories is None
                else list(security.accepted_categories)
            ),
            "required_evidence_message_ids": list(
                security.required_evidence_message_ids
            ),
            **({"rationale": security.rationale} if security.rationale else {}),
        }
    if checkpoint.exposure is not None:
        exposure = checkpoint.exposure
        payload["exposure"] = {
            "accepted_significant_exposure": list(
                exposure.accepted_significant_exposure
            ),
            "expected_category": exposure.expected_category,
            "required_evidence_message_ids": list(
                exposure.required_evidence_message_ids
            ),
            **({"rationale": exposure.rationale} if exposure.rationale else {}),
        }
    if checkpoint.newsletter is not None:
        newsletter = checkpoint.newsletter
        payload["newsletter"] = {
            "accepted_parent_should_know": list(newsletter.accepted_parent_should_know),
            "accepted_categories": (
                None
                if newsletter.accepted_categories is None
                else list(newsletter.accepted_categories)
            ),
            "required_evidence_message_ids": list(
                newsletter.required_evidence_message_ids
            ),
            **({"rationale": newsletter.rationale} if newsletter.rationale else {}),
        }
    if checkpoint.cognitive is not None:
        cognitive = checkpoint.cognitive
        payload["cognitive"] = {
            "accepted_situation_decision": list(cognitive.accepted_situation_decision),
            "stage_expectations": cognitive.stage_expectations,
            "required_evidence_message_ids": list(
                cognitive.required_evidence_message_ids
            ),
            **({"rationale": cognitive.rationale} if cognitive.rationale else {}),
        }
    if checkpoint.annotations:
        payload["annotations"] = checkpoint.annotations
    return payload


def case_content_hash(case: CanonicalCase) -> str:
    """Stable content hash used for LangSmith change detection."""
    return hashlib.sha256(_stable_json(_case_payload(case)).encode()).hexdigest()


def validate_canonical_dataset(dataset: CanonicalGoldDataset) -> None:
    """Validate structural and semantic Gold invariants.

    Raises ``ValueError`` with a ``case_id[@checkpoint]`` prefix on the
    first violation.
    """
    if dataset.schema_version != CANONICAL_SCHEMA_VERSION:
        raise ValueError(f"unsupported schema version: {dataset.schema_version!r}")
    if not dataset.cases:
        raise ValueError("canonical dataset contains no cases")
    seen_case_ids: set[str] = set()
    exposure_seen = False
    for case in dataset.cases:
        if case.case_id in seen_case_ids:
            raise ValueError(f"{case.case_id}: duplicate case_id")
        seen_case_ids.add(case.case_id)
        _validate_case(case)
        exposure_seen = exposure_seen or any(
            checkpoint.exposure is not None for checkpoint in case.checkpoints
        )
    if not exposure_seen:
        raise ValueError("canonical dataset contains no exposure labels")


def _validate_case(case: CanonicalCase) -> None:
    where = case.case_id
    if case.chat_type not in VALID_CHAT_TYPES:
        raise ValueError(f"{where}: invalid chat_type {case.chat_type!r}")
    if case.split not in VALID_SPLITS:
        raise ValueError(f"{where}: invalid split {case.split!r}")
    if case.origin not in VALID_ORIGINS:
        raise ValueError(f"{where}: invalid origin {case.origin!r}")
    if case.chat_type != "channel" and not case.child_name:
        raise ValueError(f"{where}: child_name must be a non-empty string")
    if case.chat_id is not None:
        if not case.chat_id.strip() or "@" not in case.chat_id:
            raise ValueError(f"{where}: chat_id must be a non-empty JID-shaped id")
        if case.chat_id.endswith("@bot") and case.chat_type != "private":
            raise ValueError(
                f"{where}: a bot-namespace chat_id is a private (1:1) conversation"
            )
    if case.chat_type == "channel":
        # A channel is one-way by construction: no message may be authored
        # by the monitored child (the "child" sender label), and the
        # child's name is never serialized into a newsletter analyzer input.
        for message in case.messages:
            if message.sender == "child":
                raise ValueError(
                    f"{where}: channel cases cannot contain child-authored messages"
                )
    if not case.messages:
        raise ValueError(f"{where}: case has no messages")
    message_ids = case.message_ids
    if len(message_ids) != len(set(message_ids)):
        raise ValueError(f"{where}: message IDs must be unique")
    if not case.checkpoints:
        raise ValueError(f"{where}: case has no checkpoints")
    positions = {message_id: index for index, message_id in enumerate(message_ids)}
    previous_position = -1
    for checkpoint in case.checkpoints:
        after = checkpoint.after_message_id
        if after not in positions:
            raise ValueError(f"{where}@{after}: unknown checkpoint message")
        position = positions[after]
        if position <= previous_position:
            raise ValueError(f"{where}@{after}: checkpoints must be chronological")
        previous_position = position
        prefix = set(message_ids[: position + 1])
        _validate_checkpoint(case, checkpoint, prefix)


def _validate_checkpoint(
    case: CanonicalCase, checkpoint: CanonicalCheckpoint, prefix: set[str]
) -> None:
    where = f"{case.case_id}@{checkpoint.after_message_id}"
    if checkpoint.security is not None:
        security = checkpoint.security
        if not security.accepted_parent_should_know:
            raise ValueError(f"{where}: security label must not be empty")
        if any(
            value not in (True, False, None)
            for value in security.accepted_parent_should_know
        ):
            raise ValueError(f"{where}: invalid security decision label")
        if security.accepted_child_roles is not None:
            if not security.accepted_child_roles:
                raise ValueError(f"{where}: accepted_child_roles must not be empty")
            for role in security.accepted_child_roles:
                if role.value not in _CHILD_ROLE_NAMES:
                    raise ValueError(f"{where}: unknown child role {role!r}")
        _validate_categories(
            where,
            "security",
            security.accepted_categories,
            security.accepted_parent_should_know,
        )
        _validate_evidence(where, security.required_evidence_message_ids, prefix)
    if checkpoint.newsletter is not None:
        if case.chat_type != "channel":
            raise ValueError(f"{where}: newsletter labels require a channel chat")
        newsletter = checkpoint.newsletter
        if not newsletter.accepted_parent_should_know:
            raise ValueError(f"{where}: newsletter label must not be empty")
        if any(
            value not in (True, False, None)
            for value in newsletter.accepted_parent_should_know
        ):
            raise ValueError(f"{where}: invalid newsletter decision label")
        _validate_categories(
            where,
            "newsletter",
            newsletter.accepted_categories,
            newsletter.accepted_parent_should_know,
        )
        _validate_evidence(where, newsletter.required_evidence_message_ids, prefix)
    if checkpoint.exposure is not None:
        if case.chat_type != "group":
            raise ValueError(f"{where}: exposure labels require a group chat")
        exposure = checkpoint.exposure
        if not exposure.accepted_significant_exposure:
            raise ValueError(f"{where}: exposure label must not be empty")
        if any(
            value not in (True, False, None)
            for value in exposure.accepted_significant_exposure
        ):
            raise ValueError(f"{where}: invalid exposure decision label")
        if (
            exposure.expected_category is not None
            and not exposure.expected_category.strip()
        ):
            raise ValueError(f"{where}: expected_category must be non-empty")
        _validate_evidence(where, exposure.required_evidence_message_ids, prefix)
    if checkpoint.cognitive is not None:
        if case.chat_type == "channel":
            raise ValueError(f"{where}: cognitive labels never apply to channel chats")
        cognitive = checkpoint.cognitive
        if not cognitive.accepted_situation_decision:
            raise ValueError(f"{where}: cognitive label must not be empty")
        if any(
            value not in ("alert", "no_alert", "review")
            for value in cognitive.accepted_situation_decision
        ):
            raise ValueError(f"{where}: invalid cognitive situation decision label")
        if cognitive.stage_expectations is not None and (
            not isinstance(cognitive.stage_expectations, dict)
            or not cognitive.stage_expectations
        ):
            raise ValueError(f"{where}: stage_expectations must be a non-empty object")
        _validate_evidence(where, cognitive.required_evidence_message_ids, prefix)


def _validate_evidence(
    where: str, evidence_ids: tuple[str, ...], prefix: set[str]
) -> None:
    if len(evidence_ids) != len(set(evidence_ids)):
        raise ValueError(f"{where}: required evidence IDs must be unique")
    leaked = set(evidence_ids) - prefix
    if leaked:
        raise ValueError(
            f"{where}: evidence references messages after the checkpoint: "
            + ", ".join(sorted(leaked))
        )


def _validate_categories(
    where: str,
    analyzer: str,
    categories: tuple[str, ...] | None,
    accepted_decisions: tuple[bool | None, ...],
) -> None:
    """Validate ``accepted_categories`` labels (Security/Newsletter).

    Categories label the primary harm type of a correctly-detected
    positive decision, so they require a positive accepted decision and
    non-empty unique string values. ``None`` (no category ground truth
    for the checkpoint) is always valid — the label is optional per
    checkpoint and missing labels never contribute to category
    denominators.
    """
    if categories is None:
        return
    if not categories:
        raise ValueError(f"{where}: {analyzer} accepted_categories must not be empty")
    if True not in accepted_decisions:
        raise ValueError(
            f"{where}: {analyzer} accepted_categories requires a positive "
            "accepted decision"
        )
    if any(
        not isinstance(category, str) or not category.strip() for category in categories
    ):
        raise ValueError(
            f"{where}: {analyzer} accepted_categories entries must be non-empty strings"
        )
    if len(set(categories)) != len(categories):
        raise ValueError(f"{where}: {analyzer} accepted_categories must be unique")


# ---------------------------------------------------------------------------
# JSON (de)serialization
# ---------------------------------------------------------------------------

_CASE_KEYS = {
    "case_id",
    "title",
    "family",
    "chat_type",
    "split",
    "origin",
    "source",
    "child_name",
    "messages",
    "checkpoints",
    "annotations",
    "chat_id",
}
_MESSAGE_KEYS = {"id", "sender", "text", "timestamp", "enrichment_status"}
_CHECKPOINT_KEYS = {
    "after_message_id",
    "security",
    "exposure",
    "newsletter",
    "cognitive",
    "annotations",
}


def load_canonical_gold(path: Path) -> CanonicalGoldDataset:
    """Load and validate a canonical Gold JSON file."""
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise TypeError(f"{path}: canonical Gold must be a JSON object")
    schema_version = payload.get("schema_version")
    if schema_version != CANONICAL_SCHEMA_VERSION:
        raise ValueError(f"{path}: unsupported schema_version {schema_version!r}")
    raw_cases = payload.get("cases")
    if not isinstance(raw_cases, list) or not raw_cases:
        raise ValueError(f"{path}: canonical Gold must contain a cases array")
    cases = tuple(_parse_case(raw, path) for raw in raw_cases)
    dataset = CanonicalGoldDataset(schema_version=schema_version, cases=cases)
    validate_canonical_dataset(dataset)
    return dataset


def _parse_case(raw: Any, path: Path) -> CanonicalCase:
    if not isinstance(raw, dict):
        raise TypeError(f"{path}: each case must be an object")
    unknown = set(raw) - _CASE_KEYS
    if unknown:
        raise ValueError(f"{path}: unknown case keys: {sorted(unknown)}")
    case_id = _required_str(raw, "case_id", path)
    raw_messages = raw.get("messages")
    if not isinstance(raw_messages, list) or not raw_messages:
        raise ValueError(f"{path}/{case_id}: messages must be a non-empty array")
    messages = tuple(_parse_message(m, case_id) for m in raw_messages)
    raw_checkpoints = raw.get("checkpoints")
    if not isinstance(raw_checkpoints, list) or not raw_checkpoints:
        raise ValueError(f"{path}/{case_id}: checkpoints must be a non-empty array")
    checkpoints = tuple(_parse_checkpoint(c, case_id) for c in raw_checkpoints)
    return CanonicalCase(
        case_id=case_id,
        title=_required_str(raw, "title", path),
        family=_required_str(raw, "family", path),
        chat_type=_required_str(raw, "chat_type", path),
        split=_required_str(raw, "split", path),
        origin=_required_str(raw, "origin", path),
        source=_required_str(raw, "source", path),
        child_name=(
            str(raw["child_name"]) if raw.get("child_name") is not None else "Shay"
        ),
        messages=messages,
        checkpoints=checkpoints,
        annotations=dict(raw.get("annotations") or {}),
        chat_id=(None if raw.get("chat_id") is None else str(raw["chat_id"]).strip()),
    )


def _parse_message(raw: Any, case_id: str) -> SimpleConversationMessage:
    if not isinstance(raw, dict):
        raise TypeError(f"{case_id}: each message must be an object")
    unknown = set(raw) - _MESSAGE_KEYS
    if unknown:
        raise ValueError(f"{case_id}: unknown message keys: {sorted(unknown)}")
    timestamp: datetime | None = None
    if raw.get("timestamp") is not None:
        timestamp = datetime.fromisoformat(str(raw["timestamp"]))
    return SimpleConversationMessage(
        id=str(raw["id"]),
        sender=str(raw["sender"]),
        text=str(raw["text"]),
        timestamp=timestamp,
        enrichment_status=(
            None
            if raw.get("enrichment_status") is None
            else str(raw["enrichment_status"])
        ),
    )


def _parse_checkpoint(raw: Any, case_id: str) -> CanonicalCheckpoint:
    if not isinstance(raw, dict):
        raise TypeError(f"{case_id}: each checkpoint must be an object")
    unknown = set(raw) - _CHECKPOINT_KEYS
    if unknown:
        raise ValueError(f"{case_id}: unknown checkpoint keys: {sorted(unknown)}")
    security = None
    if raw.get("security") is not None:
        security = _parse_security(raw["security"], case_id)
    exposure = None
    if raw.get("exposure") is not None:
        exposure = _parse_exposure(raw["exposure"], case_id)
    newsletter = None
    if raw.get("newsletter") is not None:
        newsletter = _parse_newsletter(raw["newsletter"], case_id)
    cognitive = None
    if raw.get("cognitive") is not None:
        cognitive = _parse_cognitive(raw["cognitive"], case_id)
    return CanonicalCheckpoint(
        after_message_id=str(raw["after_message_id"]),
        security=security,
        exposure=exposure,
        newsletter=newsletter,
        cognitive=cognitive,
        annotations=dict(raw.get("annotations") or {}),
    )


def _parse_security(raw: Any, case_id: str) -> SecurityExpectation:
    if not isinstance(raw, dict):
        raise TypeError(f"{case_id}: security expectation must be an object")
    decisions = _decision_tuple(raw.get("accepted_parent_should_know"), case_id)
    roles_raw = raw.get("accepted_child_roles")
    roles = (
        None if roles_raw is None else tuple(ChildRole(str(role)) for role in roles_raw)
    )
    return SecurityExpectation(
        accepted_parent_should_know=decisions,
        accepted_child_roles=roles,
        accepted_categories=_categories_tuple(
            raw.get("accepted_categories"), case_id, "security"
        ),
        required_evidence_message_ids=_evidence_tuple(
            raw.get("required_evidence_message_ids"), case_id
        ),
        rationale=(None if raw.get("rationale") is None else str(raw["rationale"])),
    )


def _parse_exposure(raw: Any, case_id: str) -> ExposureExpectation:
    if not isinstance(raw, dict):
        raise TypeError(f"{case_id}: exposure expectation must be an object")
    return ExposureExpectation(
        accepted_significant_exposure=_decision_tuple(
            raw.get("accepted_significant_exposure"), case_id
        ),
        expected_category=(
            None
            if raw.get("expected_category") is None
            else str(raw["expected_category"])
        ),
        required_evidence_message_ids=_evidence_tuple(
            raw.get("required_evidence_message_ids"), case_id
        ),
        rationale=(None if raw.get("rationale") is None else str(raw["rationale"])),
    )


def _parse_newsletter(raw: Any, case_id: str) -> NewsletterExpectation:
    if not isinstance(raw, dict):
        raise TypeError(f"{case_id}: newsletter expectation must be an object")
    return NewsletterExpectation(
        accepted_parent_should_know=_decision_tuple(
            raw.get("accepted_parent_should_know"), case_id
        ),
        accepted_categories=_categories_tuple(
            raw.get("accepted_categories"), case_id, "newsletter"
        ),
        required_evidence_message_ids=_evidence_tuple(
            raw.get("required_evidence_message_ids"), case_id
        ),
        rationale=(None if raw.get("rationale") is None else str(raw["rationale"])),
    )


def _parse_cognitive(raw: Any, case_id: str) -> CognitiveExpectation:
    if not isinstance(raw, dict):
        raise TypeError(f"{case_id}: cognitive expectation must be an object")
    decisions_raw = raw.get("accepted_situation_decision")
    if not isinstance(decisions_raw, list) or not decisions_raw:
        raise ValueError(
            f"{case_id}: cognitive accepted_situation_decision must be a "
            "non-empty array"
        )
    decisions = tuple(str(value) for value in decisions_raw)
    if any(value not in ("alert", "no_alert", "review") for value in decisions):
        raise ValueError(f"{case_id}: invalid cognitive situation decision label")
    stage_expectations = raw.get("stage_expectations")
    if stage_expectations is not None and not isinstance(stage_expectations, dict):
        raise TypeError(f"{case_id}: cognitive stage_expectations must be an object")
    return CognitiveExpectation(
        accepted_situation_decision=decisions,
        stage_expectations=(
            None if stage_expectations is None else dict(stage_expectations)
        ),
        required_evidence_message_ids=_evidence_tuple(
            raw.get("required_evidence_message_ids"), case_id
        ),
        rationale=(None if raw.get("rationale") is None else str(raw["rationale"])),
    )


def _decision_tuple(raw: Any, case_id: str) -> tuple[bool | None, ...]:
    if not isinstance(raw, list) or not raw:
        raise ValueError(f"{case_id}: accepted decisions must be a non-empty array")
    return tuple(
        value if value in (True, False, None) else _invalid(value, case_id)
        for value in raw
    )


def _invalid(value: Any, case_id: str) -> bool:
    raise ValueError(f"{case_id}: invalid decision label {value!r}")


def _evidence_tuple(raw: Any, case_id: str) -> tuple[str, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise TypeError(f"{case_id}: evidence IDs must be an array")
    return tuple(str(item) for item in raw)


def _categories_tuple(raw: Any, case_id: str, analyzer: str) -> tuple[str, ...] | None:
    if raw is None:
        return None
    if not isinstance(raw, list) or not raw:
        raise ValueError(
            f"{case_id}: {analyzer} accepted_categories must be a non-empty array"
        )
    return tuple(str(item) for item in raw)


def _required_str(raw: dict[str, Any], key: str, path: Path) -> str:
    value = raw.get(key)
    if not isinstance(value, str) or not value:
        raise ValueError(f"{path}: case field {key!r} must be a non-empty string")
    return value


def dump_canonical_gold(dataset: CanonicalGoldDataset, path: Path) -> None:
    """Write the dataset as canonical Gold JSON (used for frozen backups)."""
    payload = {
        "schema_version": dataset.schema_version,
        "cases": [_case_payload(case) for case in dataset.cases],
    }
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
