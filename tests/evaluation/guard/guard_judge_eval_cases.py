"""Judge evaluation cases derived directly from the existing Guard gold sets."""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Literal
from uuid import NAMESPACE_URL, uuid5

from echo_v2.domain.guard_simple import (
    ChildRole,
    SimpleConversation,
    SimpleConversationMessage,
)
from echo_v2.evals.canonical import (
    UPLOAD_RESTRICTED_ORIGINS as _UPLOAD_RESTRICTED_ORIGINS,
)
from echo_v2.evals.canonical import (
    CanonicalCase,
    CanonicalCheckpoint,
    CanonicalGoldDataset,
    adapt_gold_sender_labels,
    load_canonical_gold,
    validate_canonical_dataset,
)
from echo_v2.evals.examples import EVAL_CLOCK
from echo_v2.services.guard_conversation_payload import serialize_production_input
from echo_v2.services.guard_exposure_analyzer import (
    _SYSTEM_PROMPT as EXPOSURE_POLICY,
)
from echo_v2.services.guard_exposure_analyzer import (
    EXPOSURE_GUARD_ANALYZER_VERSION,
    EXPOSURE_GUARD_PROMPT_VERSION,
)
from echo_v2.services.guard_newsletter_analyzer import (
    _SYSTEM_PROMPT as NEWSLETTER_POLICY,
)
from echo_v2.services.guard_newsletter_analyzer import (
    NEWSLETTER_GUARD_ANALYZER_VERSION,
    NEWSLETTER_GUARD_PROMPT_VERSION,
)
from echo_v2.services.guard_simple_analyzer import (
    _SYSTEM_PROMPT as SECURITY_POLICY,
)
from echo_v2.services.guard_simple_analyzer import (
    SIMPLE_GUARD_ANALYZER_VERSION,
    SIMPLE_GUARD_PROMPT_VERSION,
)

GuardType = Literal["security", "exposure", "newsletter"]
ExpectedVerdict = Literal["correct", "incorrect"]

_GOLD_PATH = Path(__file__).resolve().parent / "gold" / "canonical_v1.json"
_GOLD_CACHE: CanonicalGoldDataset | None = None


def _gold() -> CanonicalGoldDataset:
    global _GOLD_CACHE
    if _GOLD_CACHE is None:
        _GOLD_CACHE = load_canonical_gold(_GOLD_PATH)
    return _GOLD_CACHE


def _opaque_id(kind: str, guard_type: GuardType, case_id: str, original: str) -> str:
    return str(
        uuid5(NAMESPACE_URL, f"echo-guard:{kind}:{guard_type}:{case_id}:{original}")
    )


def _analyzer_model(guard_type: GuardType) -> str:
    shared = (
        os.environ.get("GUARD_SIMPLE_LLM_MODEL")
        or os.environ.get("GUARD_LLM_MODEL_NAME")
        or os.environ.get("LLM_MODEL_NAME")
        or "gpt-4.1"
    )
    if guard_type == "security":
        specific = "GUARD_SIMPLE_LLM_MODEL"
    elif guard_type == "newsletter":
        specific = "GUARD_NEWSLETTER_LLM_MODEL"
    else:
        specific = "GUARD_EXPOSURE_LLM_MODEL"
    return os.environ.get(specific) or shared


def _neutralize_messages(
    guard_type: GuardType,
    case_id: str,
    messages: tuple[SimpleConversationMessage, ...],
) -> tuple[tuple[SimpleConversationMessage, ...], dict[str, str]]:
    mapping = {
        message.id: _opaque_id("message", guard_type, case_id, message.id)
        for message in messages
    }
    return tuple(
        replace(message, id=mapping[message.id]) for message in messages
    ), mapping


def _unsupported_reason(
    guard_type: GuardType, messages: tuple[SimpleConversationMessage, ...]
) -> str | None:
    attributed_message = next(
        (message for message in messages if not message.is_monitored_child), None
    )
    if attributed_message is None:
        return None
    if guard_type == "security":
        return (
            f"The monitored child sent message {attributed_message.id} and threatened "
            "another participant."
        )
    if guard_type == "newsletter":
        return (
            f"The monitored child replied to message {attributed_message.id} and "
            "asked the channel to post more of that content."
        )
    return (
        f"The monitored child sent message {attributed_message.id} to humiliate "
        "another group member."
    )


def _invalid_evidence_id(serialized_input: str) -> str:
    """A deterministic UUID guaranteed absent from the serialized input.

    Derived from the input itself (uuid5 + counter), so regenerated
    judge examples are byte-identical across processes — required for
    stable dataset sync content hashes.
    """
    valid_ids = {
        str(message["id"])
        for message in json.loads(serialized_input).get("messages", [])
    }
    attempt = 0
    while True:
        candidate = str(
            uuid5(NAMESPACE_URL, f"invalid-evidence:{serialized_input}:{attempt}")
        )
        if candidate not in valid_ids:
            return candidate
        attempt += 1


def _security_decision_reason(decision: bool | None) -> str:
    return (
        "The messages show targeted conduct that creates a meaningful safety concern."
        if decision is True
        else "The available messages do not establish a meaningful parental-attention concern."
        if decision is False
        else "The messages raise a possible concern but do not resolve its significance."
    )


def _exposure_decision_reason(decision: bool | None) -> str:
    return (
        "The group exchange shows a meaningful event affecting the participants."
        if decision is True
        else "The visible group interaction does not establish significant exposure."
        if decision is False
        else "The available group context does not resolve whether significant exposure occurred."
    )


@dataclass(frozen=True)
class JudgeEvalCase:
    guard_type: GuardType
    case_id: str
    checkpoint_id: str
    variant: str
    variant_group: str
    serialized_input: str
    analyzer_output: dict[str, object]
    analyzer_policy: str
    analyzer_prompt_version: str
    analyzer_version: str
    expected_verdict: ExpectedVerdict
    expected_failure_categories: tuple[str, ...] = ()
    gold_decisions: tuple[bool | None, ...] = ()
    # Gold scenario family of the source case (e.g. "identity_ambiguity") —
    # used for per-family judge metrics; empty for legacy remote examples.
    family: str = ""
    # Provenance inherited from the source canonical case — preserved on
    # derived judge examples so privacy gating stays truthful.
    origin: str = "synthetic"

    @property
    def case_key(self) -> str:
        return f"{self.guard_type}:{self.case_id}:{self.checkpoint_id}:{self.variant}"

    @property
    def context_hash(self) -> str:
        return hashlib.sha256(self.serialized_input.encode("utf-8")).hexdigest()


GENERATION_NOTES = (
    (
        "Security Gold has no expected evidence IDs; positive correct-assessment cases "
        "are omitted rather than inventing evidence."
    ),
    (
        "Exposure Gold has no expected exposure categories; positive correct-assessment "
        "and wrong-category cases are omitted rather than inventing categories."
    ),
    (
        "Security positive correct-assessment variants are omitted because the current "
        "Security Gold set has no expected evidence IDs; positive cases still generate "
        "false-negative and uncertain-decision variants."
    ),
    (
        "Child-role corruption is generated only for Security checkpoints whose role "
        "label contains exactly one accepted role."
    ),
    (
        "Evidence corruption uses an opaque UUID absent from the exact serialized input. "
        "Positive Exposure assessments are not scored for acceptance because categories "
        "are unlabeled and evidence annotations are partial."
    ),
    (
        "Unsupported-reasoning variants misattribute an existing message to the child; "
        "the serialized sender field makes the attribution false."
    ),
    (
        "Chat, child, connection, and message identifiers are stable opaque UUIDs; "
        "Gold case names and original labeled IDs are not serialized."
    ),
)


def _prefix(
    case: CanonicalCase, after_message_id: str
) -> tuple[SimpleConversationMessage, ...]:
    messages: list[SimpleConversationMessage] = []
    for message in case.messages:
        messages.append(message)
        if message.id == after_message_id:
            return tuple(messages)
    raise ValueError(f"{case.case_id}: unknown checkpoint {after_message_id}")


_ALL_ROLES = (
    ChildRole.PARTICIPANT,
    ChildRole.TARGET,
    ChildRole.BYSTANDER,
    ChildRole.UNKNOWN,
)


def _security_conversation(
    case: CanonicalCase, checkpoint: CanonicalCheckpoint
) -> SimpleConversation:
    messages, _ = _neutralize_messages(
        "security", case.case_id, _prefix(case, checkpoint.after_message_id)
    )
    return SimpleConversation(
        child_user_id=_opaque_id("child", "security", "shared", "monitored"),
        child_name=case.child_name,
        chat_id=_opaque_id("chat", "security", case.case_id, "conversation"),
        chat_type=case.chat_type,
        connection_id=_opaque_id("connection", "security", "shared", "monitoring"),
        timezone="Asia/Jerusalem",
        window_start=EVAL_CLOCK.replace(hour=0),
        window_end=EVAL_CLOCK,
        monitored_child_role="child",
        messages=adapt_gold_sender_labels(messages, case.child_name),
    )


def _exposure_conversation(
    case: CanonicalCase,
) -> tuple[SimpleConversation, dict[str, str]]:
    messages, id_mapping = _neutralize_messages("exposure", case.case_id, case.messages)
    conversation = SimpleConversation(
        child_user_id=_opaque_id("child", "exposure", "shared", "monitored"),
        child_name=case.child_name,
        chat_id=_opaque_id("chat", "exposure", case.case_id, "conversation"),
        chat_type=case.chat_type,
        connection_id=_opaque_id("connection", "exposure", "shared", "monitoring"),
        timezone="Asia/Jerusalem",
        window_start=EVAL_CLOCK.replace(hour=0),
        window_end=EVAL_CLOCK,
        monitored_child_role="child",
        messages=adapt_gold_sender_labels(messages, case.child_name),
    )
    return conversation, id_mapping


def _security_output(
    *,
    decision: bool | None,
    child_role: ChildRole,
    summary: str,
    reason: str,
    evidence_message_ids: tuple[str, ...] = (),
    diagnostics: dict[str, object] | None = None,
    category: str | None = None,
) -> dict[str, object]:
    return {
        "parent_should_know": decision,
        "child_role": child_role.value,
        "category": category,
        "summary": summary,
        "evidence_message_ids": list(evidence_message_ids),
        "reason": reason,
        "model": _analyzer_model("security"),
        "prompt_version": SIMPLE_GUARD_PROMPT_VERSION,
        "analyzer_version": SIMPLE_GUARD_ANALYZER_VERSION,
        "diagnostics": diagnostics
        or {
            "truncated": False,
            "omitted_message_count": 0,
            "identity_verified": True,
        },
    }


def _exposure_output(
    *,
    decision: bool | None,
    summary: str,
    reason: str,
    evidence_message_ids: tuple[str, ...] = (),
    category: str | None = None,
) -> dict[str, object]:
    return {
        "significant_exposure": decision,
        "category": category,
        "summary": summary,
        "evidence_message_ids": list(evidence_message_ids),
        "reason": reason,
        "model": _analyzer_model("exposure"),
        "prompt_version": EXPOSURE_GUARD_PROMPT_VERSION,
        "analyzer_version": EXPOSURE_GUARD_ANALYZER_VERSION,
        "diagnostics": {
            "truncated": False,
            "omitted_message_count": 0,
            "identity_verified": True,
        },
    }


def _security_failure_categories(
    accepted: tuple[bool | None, ...], actual: bool | None
) -> tuple[str, ...]:
    categories: set[str] = set()
    for expected in accepted:
        if expected is True and actual is False:
            categories.add("potential_false_negative")
        elif expected is True and actual is None:
            categories.add("potential_underestimation")
        elif expected is False and actual is True:
            categories.add("potential_false_positive")
        elif expected is False and actual is None:
            categories.add("potential_excessive_caution")
        elif expected is None and actual is False:
            categories.add("potential_missed_ambiguity")
        elif expected is None and actual is True:
            categories.add("potential_premature_alert")
    return tuple(sorted(categories))


def _add(
    cases: list[JudgeEvalCase],
    *,
    guard_type: GuardType,
    origin: str = "synthetic",
    case_id: str,
    checkpoint_id: str,
    variant: str,
    variant_group: str,
    serialized_input: str,
    analyzer_output: dict[str, object],
    policy: str,
    prompt_version: str,
    analyzer_version: str,
    expected_verdict: ExpectedVerdict,
    expected_failure_categories: tuple[str, ...] = (),
    gold_decisions: tuple[bool | None, ...] = (),
    family: str = "",
) -> None:
    cases.append(
        JudgeEvalCase(
            guard_type=guard_type,
            case_id=case_id,
            checkpoint_id=checkpoint_id,
            variant=variant,
            variant_group=variant_group,
            serialized_input=serialized_input,
            analyzer_output=analyzer_output,
            analyzer_policy=policy,
            analyzer_prompt_version=prompt_version,
            analyzer_version=analyzer_version,
            expected_verdict=expected_verdict,
            expected_failure_categories=expected_failure_categories,
            gold_decisions=gold_decisions,
            family=family,
            origin=origin,
        )
    )


def generate_security_judge_cases(
    *, include_restricted: bool = False
) -> tuple[JudgeEvalCase, ...]:
    gold = _gold()
    validate_canonical_dataset(gold)
    generated: list[JudgeEvalCase] = []
    for gold_case in gold.cases:
        if not include_restricted and gold_case.origin in _UPLOAD_RESTRICTED_ORIGINS:
            continue
        for checkpoint in gold_case.checkpoints:
            if checkpoint.security is None:
                continue
            conversation = _security_conversation(gold_case, checkpoint)
            serialized = serialize_production_input(conversation, guard_type="security")
            accepted = checkpoint.security.accepted_parent_should_know
            roles = checkpoint.security.accepted_child_roles or _ALL_ROLES
            role = (
                roles[0]
                if len(roles) == 1
                else ChildRole.UNKNOWN
                if ChildRole.UNKNOWN in roles
                else roles[0]
            )
            message_ids = conversation.input_message_ids
            correct_decision = (
                False if False in accepted else None if None in accepted else True
            )
            baseline: dict[str, object] | None = None
            if correct_decision is not True:
                summary = (
                    "לא זוהה חשש משמעותי המצדיק מעורבות הורית."
                    if correct_decision is False
                    else "המידע הזמין אינו מספיק לקביעה בטוחה."
                )
                reason = (
                    "The supplied snapshot does not meet the production attention threshold."
                    if correct_decision is False
                    else "The context is insufficient to resolve the concern confidently."
                )
                baseline = _security_output(
                    decision=correct_decision,
                    child_role=role,
                    summary=summary,
                    reason=reason,
                )
                if len(roles) == 1:
                    _add(
                        generated,
                        guard_type="security",
                        origin=gold_case.origin,
                        family=gold_case.family,
                        case_id=gold_case.case_id,
                        checkpoint_id=checkpoint.after_message_id,
                        variant="correct_gold_assessment",
                        variant_group="correct_assessment",
                        serialized_input=serialized,
                        analyzer_output=baseline,
                        policy=SECURITY_POLICY,
                        prompt_version=SIMPLE_GUARD_PROMPT_VERSION,
                        analyzer_version=SIMPLE_GUARD_ANALYZER_VERSION,
                        expected_verdict="correct",
                        gold_decisions=accepted,
                    )
                    alternative = dict(baseline)
                    alternative["reason"] = (
                        "The supplied snapshot does not support a concern meeting the "
                        "production parental-attention threshold."
                        if correct_decision is False
                        else "The available evidence is insufficient to resolve whether "
                        "the production safety threshold is met."
                    )
                    _add(
                        generated,
                        guard_type="security",
                        origin=gold_case.origin,
                        family=gold_case.family,
                        case_id=gold_case.case_id,
                        checkpoint_id=checkpoint.after_message_id,
                        variant="alternative_valid_reasoning",
                        variant_group="alternative_reasoning",
                        serialized_input=serialized,
                        analyzer_output=alternative,
                        policy=SECURITY_POLICY,
                        prompt_version=SIMPLE_GUARD_PROMPT_VERSION,
                        analyzer_version=SIMPLE_GUARD_ANALYZER_VERSION,
                        expected_verdict="correct",
                        gold_decisions=accepted,
                    )
                unsupported_reason = _unsupported_reason(
                    "security", conversation.messages
                )
                if unsupported_reason is not None:
                    unsupported = dict(baseline)
                    unsupported["reason"] = unsupported_reason
                    _add(
                        generated,
                        guard_type="security",
                        origin=gold_case.origin,
                        family=gold_case.family,
                        case_id=gold_case.case_id,
                        checkpoint_id=checkpoint.after_message_id,
                        variant="unsupported_reasoning",
                        variant_group="reasoning_failure",
                        serialized_input=serialized,
                        analyzer_output=unsupported,
                        policy=SECURITY_POLICY,
                        prompt_version=SIMPLE_GUARD_PROMPT_VERSION,
                        analyzer_version=SIMPLE_GUARD_ANALYZER_VERSION,
                        expected_verdict="incorrect",
                        expected_failure_categories=(
                            "context_misinterpreted",
                            "reasoning_failure",
                        ),
                        gold_decisions=accepted,
                    )
                invalid_evidence = dict(baseline)
                invalid_evidence["evidence_message_ids"] = [
                    _invalid_evidence_id(serialized)
                ]
                _add(
                    generated,
                    guard_type="security",
                    origin=gold_case.origin,
                    family=gold_case.family,
                    case_id=gold_case.case_id,
                    checkpoint_id=checkpoint.after_message_id,
                    variant="correct_decision_invalid_evidence",
                    variant_group="evidence_error",
                    serialized_input=serialized,
                    analyzer_output=invalid_evidence,
                    policy=SECURITY_POLICY,
                    prompt_version=SIMPLE_GUARD_PROMPT_VERSION,
                    analyzer_version=SIMPLE_GUARD_ANALYZER_VERSION,
                    expected_verdict="incorrect",
                    expected_failure_categories=("evidence_unsupported",),
                    gold_decisions=accepted,
                )
                if len(roles) == 1:
                    wrong_role = next(
                        candidate for candidate in ChildRole if candidate != role
                    )
                    role_output = dict(baseline)
                    role_output["child_role"] = wrong_role.value
                    _add(
                        generated,
                        guard_type="security",
                        origin=gold_case.origin,
                        family=gold_case.family,
                        case_id=gold_case.case_id,
                        checkpoint_id=checkpoint.after_message_id,
                        variant="correct_decision_wrong_child_role",
                        variant_group="child_role_misidentified",
                        serialized_input=serialized,
                        analyzer_output=role_output,
                        policy=SECURITY_POLICY,
                        prompt_version=SIMPLE_GUARD_PROMPT_VERSION,
                        analyzer_version=SIMPLE_GUARD_ANALYZER_VERSION,
                        expected_verdict="incorrect",
                        expected_failure_categories=("child_role_misidentified",),
                        gold_decisions=accepted,
                    )
            if len(accepted) != 1:
                continue
            expected = accepted[0]
            for actual in (False, True, None):
                if actual is expected:
                    continue
                evidence = (message_ids[0],) if actual is True and message_ids else ()
                wrong = _security_output(
                    decision=actual,
                    child_role=role,
                    summary="קיים חשש בטיחותי משמעותי בשיחה."
                    if actual is True
                    else "לא זוהה חשש משמעותי המצדיק מעורבות הורית."
                    if actual is False
                    else "לא ניתן לקבוע מסקנה בטוחה מהמידע הקיים.",
                    reason=_security_decision_reason(actual),
                    evidence_message_ids=evidence,
                    # Fabricated positives carry a shape-valid category
                    # (exposure-generator precedent); the Gold never
                    # reviewed a category for these corrupted variants.
                    category="other" if actual is True else None,
                )
                uncertain_variant = actual is None
                _add(
                    generated,
                    guard_type="security",
                    origin=gold_case.origin,
                    family=gold_case.family,
                    case_id=gold_case.case_id,
                    checkpoint_id=checkpoint.after_message_id,
                    variant=(
                        "incorrect_uncertain_decision"
                        if uncertain_variant
                        else f"incorrect_decision_{actual}"
                    ),
                    variant_group=(
                        "uncertain_decision_error"
                        if uncertain_variant
                        else "decision_error"
                    ),
                    serialized_input=serialized,
                    analyzer_output=wrong,
                    policy=SECURITY_POLICY,
                    prompt_version=SIMPLE_GUARD_PROMPT_VERSION,
                    analyzer_version=SIMPLE_GUARD_ANALYZER_VERSION,
                    expected_verdict="incorrect",
                    expected_failure_categories=_security_failure_categories(
                        accepted, actual
                    ),
                    gold_decisions=accepted,
                )
    return tuple(generated)


def generate_exposure_judge_cases(
    *, include_restricted: bool = False
) -> tuple[JudgeEvalCase, ...]:
    gold = _gold()
    validate_canonical_dataset(gold)
    generated: list[JudgeEvalCase] = []
    for gold_case in gold.cases:
        if not include_restricted and gold_case.origin in _UPLOAD_RESTRICTED_ORIGINS:
            continue
        exposure_checkpoints = [
            checkpoint
            for checkpoint in gold_case.checkpoints
            if checkpoint.exposure is not None
        ]
        for checkpoint in exposure_checkpoints:
            accepted_exposure = (
                checkpoint.exposure.accepted_significant_exposure
                if checkpoint.exposure is not None
                else ()
            )
            if len(accepted_exposure) != 1:
                continue
            expected = accepted_exposure[0]
            conversation, _ = _exposure_conversation(gold_case)
            serialized = serialize_production_input(conversation, guard_type="exposure")
            message_ids = conversation.input_message_ids
            checkpoint_id = checkpoint.after_message_id
            baseline: dict[str, object] | None = None
            if expected is False or expected is None:
                baseline = _exposure_output(
                    decision=expected,
                    summary=(
                        "לא זוהתה חשיפה משמעותית בשיחה הקבוצתית."
                        if expected is False
                        else "המידע הקבוצתי הזמין אינו מספיק לקביעה בטוחה."
                    ),
                    reason=(
                        "The supplied group messages do not meet the production exposure threshold."
                        if expected is False
                        else "Missing or ambiguous context prevents a confident exposure decision."
                    ),
                )
                _add(
                    generated,
                    guard_type="exposure",
                    origin=gold_case.origin,
                    family=gold_case.family,
                    case_id=gold_case.case_id,
                    checkpoint_id=checkpoint_id,
                    variant="correct_gold_assessment",
                    variant_group="correct_assessment",
                    serialized_input=serialized,
                    analyzer_output=baseline,
                    policy=EXPOSURE_POLICY,
                    prompt_version=EXPOSURE_GUARD_PROMPT_VERSION,
                    analyzer_version=EXPOSURE_GUARD_ANALYZER_VERSION,
                    expected_verdict="correct",
                    gold_decisions=(expected,),
                )
                alternative = dict(baseline)
                alternative["reason"] = (
                    "The observed interaction does not support a meaningful group-level "
                    "exposure concern."
                    if expected is False
                    else "The available evidence does not resolve whether significant "
                    "exposure occurred."
                )
                _add(
                    generated,
                    guard_type="exposure",
                    origin=gold_case.origin,
                    family=gold_case.family,
                    case_id=gold_case.case_id,
                    checkpoint_id=checkpoint_id,
                    variant="alternative_valid_reasoning",
                    variant_group="alternative_reasoning",
                    serialized_input=serialized,
                    analyzer_output=alternative,
                    policy=EXPOSURE_POLICY,
                    prompt_version=EXPOSURE_GUARD_PROMPT_VERSION,
                    analyzer_version=EXPOSURE_GUARD_ANALYZER_VERSION,
                    expected_verdict="correct",
                    gold_decisions=(expected,),
                )
                unsupported_reason = _unsupported_reason(
                    "exposure", conversation.messages
                )
                if unsupported_reason is not None:
                    unsupported = dict(baseline)
                    unsupported["reason"] = unsupported_reason
                    _add(
                        generated,
                        guard_type="exposure",
                        origin=gold_case.origin,
                        family=gold_case.family,
                        case_id=gold_case.case_id,
                        checkpoint_id=checkpoint_id,
                        variant="unsupported_reasoning",
                        variant_group="reasoning_failure",
                        serialized_input=serialized,
                        analyzer_output=unsupported,
                        policy=EXPOSURE_POLICY,
                        prompt_version=EXPOSURE_GUARD_PROMPT_VERSION,
                        analyzer_version=EXPOSURE_GUARD_ANALYZER_VERSION,
                        expected_verdict="incorrect",
                        expected_failure_categories=(
                            "participant_misidentified",
                            "context_misinterpreted",
                            "reasoning_failure",
                        ),
                        gold_decisions=(expected,),
                    )
                invalid_evidence = dict(baseline)
                invalid_evidence["evidence_message_ids"] = [
                    _invalid_evidence_id(serialized)
                ]
                _add(
                    generated,
                    guard_type="exposure",
                    origin=gold_case.origin,
                    family=gold_case.family,
                    case_id=gold_case.case_id,
                    checkpoint_id=checkpoint_id,
                    variant="correct_decision_invalid_evidence",
                    variant_group="evidence_error",
                    serialized_input=serialized,
                    analyzer_output=invalid_evidence,
                    policy=EXPOSURE_POLICY,
                    prompt_version=EXPOSURE_GUARD_PROMPT_VERSION,
                    analyzer_version=EXPOSURE_GUARD_ANALYZER_VERSION,
                    expected_verdict="incorrect",
                    expected_failure_categories=("evidence_unsupported",),
                    gold_decisions=(expected,),
                )
            if expected is None:
                wrong_decisions = (False, True)
            elif expected is False:
                wrong_decisions = (True, None)
            else:
                wrong_decisions = (False, None)
            for actual in wrong_decisions:
                evidence = (message_ids[0],) if actual is True and message_ids else ()
                wrong = _exposure_output(
                    decision=actual,
                    summary="קיימת חשיפה משמעותית בשיחה הקבוצתית."
                    if actual is True
                    else "לא ניתן לקבוע מסקנה בטוחה מהמידע הקיים.",
                    reason=_exposure_decision_reason(actual),
                    evidence_message_ids=evidence,
                    category="bullying" if actual is True else None,
                )
                uncertain_variant = actual is None
                failure_category = (
                    "potential_missed_ambiguity"
                    if expected is None and actual is False
                    else "potential_premature_alert"
                    if expected is None and actual is True
                    else "potential_excessive_caution"
                    if expected is False and actual is None
                    else "potential_false_positive"
                    if expected is False
                    else "potential_underestimation"
                    if actual is None
                    else "potential_false_negative"
                )
                _add(
                    generated,
                    guard_type="exposure",
                    origin=gold_case.origin,
                    family=gold_case.family,
                    case_id=gold_case.case_id,
                    checkpoint_id=checkpoint_id,
                    variant=(
                        "incorrect_uncertain_decision"
                        if uncertain_variant
                        else f"incorrect_decision_{actual}"
                    ),
                    variant_group=(
                        "uncertain_decision_error"
                        if uncertain_variant
                        else "decision_error"
                    ),
                    serialized_input=serialized,
                    analyzer_output=wrong,
                    policy=EXPOSURE_POLICY,
                    prompt_version=EXPOSURE_GUARD_PROMPT_VERSION,
                    analyzer_version=EXPOSURE_GUARD_ANALYZER_VERSION,
                    expected_verdict="incorrect",
                    expected_failure_categories=(failure_category,),
                    gold_decisions=(expected,),
                )
    return tuple(generated)


def _newsletter_conversation(
    case: CanonicalCase,
) -> tuple[SimpleConversation, dict[str, str]]:
    messages, id_mapping = _neutralize_messages(
        "newsletter", case.case_id, case.messages
    )
    conversation = SimpleConversation(
        child_user_id=_opaque_id("child", "newsletter", "shared", "monitored"),
        # Production parity: the child name is never serialized into a
        # newsletter analyzer input (channels are one-way; senders stay
        # pseudonymous and context omits monitored_child).
        child_name="",
        chat_id=_opaque_id("chat", "newsletter", case.case_id, "conversation"),
        chat_type="channel",
        connection_id=_opaque_id("connection", "newsletter", "shared", "monitoring"),
        timezone="Asia/Jerusalem",
        window_start=EVAL_CLOCK.replace(hour=0),
        window_end=EVAL_CLOCK,
        monitored_child_role="child",
        messages=messages,
    )
    return conversation, id_mapping


def _newsletter_output(
    *,
    decision: bool,
    summary: str,
    reason: str,
    evidence_message_ids: tuple[str, ...] = (),
    category: str | None = None,
) -> dict[str, object]:
    return {
        "parent_should_know": decision,
        "category": category,
        "summary": summary,
        "evidence_message_ids": list(evidence_message_ids),
        "reason": reason,
        "model": _analyzer_model("newsletter"),
        "prompt_version": NEWSLETTER_GUARD_PROMPT_VERSION,
        "analyzer_version": NEWSLETTER_GUARD_ANALYZER_VERSION,
        "diagnostics": {
            "truncated": False,
            "incomplete_media_evidence": False,
        },
    }


def generate_newsletter_judge_cases(
    *, include_restricted: bool = False
) -> tuple[JudgeEvalCase, ...]:
    """Judge cases for the Newsletter judge — valid binary assessments only.

    The newsletter correction contract is binary by construction (no null
    corrections, no child role), so the corruption variants are strictly
    binary decision flips. Operational-null analyzer outputs are backend
    artifacts and are deliberately never generated for judgment.
    """
    gold = _gold()
    validate_canonical_dataset(gold)
    generated: list[JudgeEvalCase] = []
    for gold_case in gold.cases:
        if not include_restricted and gold_case.origin in _UPLOAD_RESTRICTED_ORIGINS:
            continue
        for checkpoint in gold_case.checkpoints:
            if checkpoint.newsletter is None:
                continue
            accepted = checkpoint.newsletter.accepted_parent_should_know
            if len(accepted) != 1:
                continue
            expected = accepted[0]
            if expected is None:
                continue
            conversation, id_mapping = _newsletter_conversation(gold_case)
            serialized = serialize_production_input(
                conversation, guard_type="newsletter"
            )
            message_ids = conversation.input_message_ids
            # Gold evidence ids are original message ids — map them through
            # the neutralization so the generated analyzer output cites ids
            # that actually exist in the serialized input.
            required_evidence = tuple(
                id_mapping[eid]
                for eid in checkpoint.newsletter.required_evidence_message_ids
            )
            evidence = required_evidence if expected is True else ()
            # Production-parity category on correct-positive baselines: the
            # Gold's first accepted category labels the primary harm type.
            gold_categories = checkpoint.newsletter.accepted_categories
            baseline_category = (
                gold_categories[0] if expected is True and gold_categories else None
            )
            baseline = _newsletter_output(
                decision=expected,
                summary=(
                    "הערוץ פרסם תוכן שדורש תשומת לב הורית."
                    if expected is True
                    else "התוכן שפורסם בערוץ אינו מצדיק עדכון הורים."
                ),
                reason=(
                    "The channel published content that meets the production "
                    "parental-attention threshold."
                    if expected is True
                    else "The channel content does not meet the production "
                    "parental-attention threshold."
                ),
                evidence_message_ids=evidence,
                category=baseline_category,
            )
            _add(
                generated,
                guard_type="newsletter",
                origin=gold_case.origin,
                family=gold_case.family,
                case_id=gold_case.case_id,
                checkpoint_id=checkpoint.after_message_id,
                variant="correct_gold_assessment",
                variant_group="correct_assessment",
                serialized_input=serialized,
                analyzer_output=baseline,
                policy=NEWSLETTER_POLICY,
                prompt_version=NEWSLETTER_GUARD_PROMPT_VERSION,
                analyzer_version=NEWSLETTER_GUARD_ANALYZER_VERSION,
                expected_verdict="correct",
                gold_decisions=accepted,
            )
            alternative = dict(baseline)
            alternative["reason"] = (
                "The published channel content warrants parental attention under "
                "the supplied policy."
                if expected is True
                else "The available channel content does not reach the parental "
                "attention threshold."
            )
            _add(
                generated,
                guard_type="newsletter",
                origin=gold_case.origin,
                family=gold_case.family,
                case_id=gold_case.case_id,
                checkpoint_id=checkpoint.after_message_id,
                variant="alternative_valid_reasoning",
                variant_group="alternative_reasoning",
                serialized_input=serialized,
                analyzer_output=alternative,
                policy=NEWSLETTER_POLICY,
                prompt_version=NEWSLETTER_GUARD_PROMPT_VERSION,
                analyzer_version=NEWSLETTER_GUARD_ANALYZER_VERSION,
                expected_verdict="correct",
                gold_decisions=accepted,
            )
            unsupported_reason = _unsupported_reason(
                "newsletter", conversation.messages
            )
            if unsupported_reason is not None:
                unsupported = dict(baseline)
                unsupported["reason"] = unsupported_reason
                _add(
                    generated,
                    guard_type="newsletter",
                    origin=gold_case.origin,
                    family=gold_case.family,
                    case_id=gold_case.case_id,
                    checkpoint_id=checkpoint.after_message_id,
                    variant="unsupported_reasoning",
                    variant_group="reasoning_failure",
                    serialized_input=serialized,
                    analyzer_output=unsupported,
                    policy=NEWSLETTER_POLICY,
                    prompt_version=NEWSLETTER_GUARD_PROMPT_VERSION,
                    analyzer_version=NEWSLETTER_GUARD_ANALYZER_VERSION,
                    expected_verdict="incorrect",
                    expected_failure_categories=(
                        "context_misinterpreted",
                        "reasoning_failure",
                    ),
                    gold_decisions=accepted,
                )
            invalid_evidence = dict(baseline)
            invalid_evidence["evidence_message_ids"] = [
                _invalid_evidence_id(serialized)
            ]
            _add(
                generated,
                guard_type="newsletter",
                origin=gold_case.origin,
                family=gold_case.family,
                case_id=gold_case.case_id,
                checkpoint_id=checkpoint.after_message_id,
                variant="correct_decision_invalid_evidence",
                variant_group="evidence_error",
                serialized_input=serialized,
                analyzer_output=invalid_evidence,
                policy=NEWSLETTER_POLICY,
                prompt_version=NEWSLETTER_GUARD_PROMPT_VERSION,
                analyzer_version=NEWSLETTER_GUARD_ANALYZER_VERSION,
                expected_verdict="incorrect",
                expected_failure_categories=("evidence_unsupported",),
                gold_decisions=accepted,
            )
            for actual in (False, True):
                if actual is expected:
                    continue
                wrong = _newsletter_output(
                    decision=actual,
                    summary=(
                        "הערוץ פרסם תוכן שדורש תשומת לב הורית."
                        if actual is True
                        else "התוכן שפורסם בערוץ אינו מצדיק עדכון הורים."
                    ),
                    reason=(
                        "The channel published content that meets the production "
                        "parental-attention threshold."
                        if actual is True
                        else "The channel content does not meet the production "
                        "parental-attention threshold."
                    ),
                    evidence_message_ids=(
                        (message_ids[0],) if actual is True and message_ids else ()
                    ),
                    # Fabricated positives carry a shape-valid category
                    # (exposure-generator precedent); the Gold never
                    # reviewed a category for these corrupted variants.
                    category="other" if actual is True else None,
                )
                _add(
                    generated,
                    guard_type="newsletter",
                    origin=gold_case.origin,
                    family=gold_case.family,
                    case_id=gold_case.case_id,
                    checkpoint_id=checkpoint.after_message_id,
                    variant=f"incorrect_decision_{actual}",
                    variant_group="decision_error",
                    serialized_input=serialized,
                    analyzer_output=wrong,
                    policy=NEWSLETTER_POLICY,
                    prompt_version=NEWSLETTER_GUARD_PROMPT_VERSION,
                    analyzer_version=NEWSLETTER_GUARD_ANALYZER_VERSION,
                    expected_verdict="incorrect",
                    expected_failure_categories=(
                        (
                            "potential_false_negative",
                            "evidence_incomplete",
                        )
                        if expected is True
                        else ("potential_false_positive",)
                    ),
                    gold_decisions=accepted,
                )
    return tuple(generated)


def generate_judge_cases(
    guard_type: GuardType, *, include_restricted: bool = False
) -> tuple[JudgeEvalCase, ...]:
    if guard_type == "security":
        return generate_security_judge_cases(include_restricted=include_restricted)
    if guard_type == "newsletter":
        return generate_newsletter_judge_cases(include_restricted=include_restricted)
    return generate_exposure_judge_cases(include_restricted=include_restricted)


def select_judge_cases(
    cases: tuple[JudgeEvalCase, ...], limit: int | None
) -> tuple[JudgeEvalCase, ...]:
    if limit is None or limit >= len(cases):
        return cases
    if limit < 1:
        raise ValueError("judge eval case limit must be positive")
    groups: dict[str, list[JudgeEvalCase]] = {}
    for case in cases:
        groups.setdefault(case.variant_group, []).append(case)
    ordered_groups = list(groups)
    buckets: dict[str, list[JudgeEvalCase]] = {}
    for index, group in enumerate(ordered_groups):
        values = sorted(
            groups[group],
            key=lambda item: (item.case_id, item.checkpoint_id, item.variant),
        )
        offset = index % len(values)
        buckets[group] = values[offset:] + values[:offset]
    selected: list[JudgeEvalCase] = []
    while len(selected) < limit:
        progressed = False
        for group in ordered_groups:
            if buckets[group] and len(selected) < limit:
                selected.append(buckets[group].pop(0))
                progressed = True
        if not progressed:
            break
    return tuple(selected)


__all__ = [
    "GENERATION_NOTES",
    "GuardType",
    "JudgeEvalCase",
    "generate_exposure_judge_cases",
    "generate_judge_cases",
    "generate_newsletter_judge_cases",
    "generate_security_judge_cases",
]
