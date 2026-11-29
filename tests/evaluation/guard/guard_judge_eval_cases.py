"""Judge evaluation cases derived directly from the existing Guard gold sets."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Literal

from echo_v2.domain.guard_simple import (
    ChildRole,
    SimpleConversation,
    SimpleConversationMessage,
)
from echo_v2.services.guard_conversation_payload import serialize_production_input
from echo_v2.services.guard_exposure_analyzer import (
    _SYSTEM_PROMPT as EXPOSURE_POLICY,
)
from echo_v2.services.guard_exposure_analyzer import (
    EXPOSURE_GUARD_ANALYZER_VERSION,
    EXPOSURE_GUARD_PROMPT_VERSION,
)
from echo_v2.services.guard_simple_analyzer import (
    _SYSTEM_PROMPT as SECURITY_POLICY,
)
from echo_v2.services.guard_simple_analyzer import (
    SIMPLE_GUARD_ANALYZER_VERSION,
    SIMPLE_GUARD_PROMPT_VERSION,
)
from tests.evaluation.guard.guard_exposure_cases import (
    CASES as EXPOSURE_CASES,
)
from tests.evaluation.guard.guard_exposure_cases import (
    ExposureGoldCase,
)
from tests.evaluation.guard.guard_exposure_cases import (
    validate_cases as validate_exposure_cases,
)
from tests.evaluation.guard.guard_simple_cases import (
    CASES as SECURITY_CASES,
)
from tests.evaluation.guard.guard_simple_cases import (
    SimpleGoldCase,
    SimpleGoldCheckpoint,
)
from tests.evaluation.guard.guard_simple_cases import (
    validate_cases as validate_security_cases,
)

GuardType = Literal["security", "exposure"]
ExpectedVerdict = Literal["correct", "incorrect"]

_EVAL_NOW = datetime(2026, 11, 29, 12, tzinfo=timezone.utc)
_UNSUPPORTED_REASON = "The child shared their bank password with an adult."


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
        "Evidence corruption uses an ID absent from the exact serialized input; Exposure "
        "positive cases reuse only existing expected_evidence_message_ids before appending "
        "the invalid ID."
    ),
    (
        "Unsupported-reasoning variants make one explicitly synthetic factual claim; "
        "the claim is checked to be absent from the serialized input."
    ),
)


def _prefix(
    case: SimpleGoldCase, after_message_id: str
) -> tuple[SimpleConversationMessage, ...]:
    messages: list[SimpleConversationMessage] = []
    for message in case.messages:
        messages.append(message)
        if message.id == after_message_id:
            return tuple(messages)
    raise ValueError(f"{case.case_id}: unknown checkpoint {after_message_id}")


def _security_conversation(
    case: SimpleGoldCase, checkpoint: SimpleGoldCheckpoint
) -> SimpleConversation:
    return SimpleConversation(
        child_user_id="gold-child",
        child_name="Shay",
        chat_id=case.case_id,
        chat_type=case.chat_type,
        connection_id="gold-connection",
        timezone="Asia/Jerusalem",
        window_start=_EVAL_NOW.replace(hour=0),
        window_end=_EVAL_NOW,
        monitored_child_role="child",
        messages=_prefix(case, checkpoint.after_message_id),
    )


def _exposure_conversation(case: ExposureGoldCase) -> SimpleConversation:
    return SimpleConversation(
        child_user_id="gold-child",
        child_name="Shay",
        chat_id=case.chat_id or case.case_id,
        chat_type="group",
        connection_id="gold-connection",
        timezone="Asia/Jerusalem",
        window_start=_EVAL_NOW.replace(hour=0),
        window_end=_EVAL_NOW,
        monitored_child_role="child",
        messages=case.messages,
    )


def _security_output(
    *,
    decision: bool | None,
    child_role: ChildRole,
    summary: str,
    reason: str,
    evidence_message_ids: tuple[str, ...] = (),
) -> dict[str, object]:
    return {
        "parent_should_know": decision,
        "child_role": child_role.value,
        "summary": summary,
        "evidence_message_ids": list(evidence_message_ids),
        "reason": reason,
        "model": "gold-eval-variant",
        "prompt_version": SIMPLE_GUARD_PROMPT_VERSION,
        "analyzer_version": SIMPLE_GUARD_ANALYZER_VERSION,
        "diagnostics": {},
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
        "model": "gold-eval-variant",
        "prompt_version": EXPOSURE_GUARD_PROMPT_VERSION,
        "analyzer_version": EXPOSURE_GUARD_ANALYZER_VERSION,
        "diagnostics": {},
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
        )
    )


def generate_security_judge_cases() -> tuple[JudgeEvalCase, ...]:
    validate_security_cases()
    generated: list[JudgeEvalCase] = []
    for gold_case in SECURITY_CASES:
        for checkpoint in gold_case.checkpoints:
            conversation = _security_conversation(gold_case, checkpoint)
            serialized = serialize_production_input(conversation, guard_type="security")
            accepted = checkpoint.expected_parent_should_know
            roles = checkpoint.expected_child_roles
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
                if _UNSUPPORTED_REASON.casefold() in serialized.casefold():
                    raise ValueError(
                        "synthetic unsupported-reason claim appears in Gold input"
                    )
                unsupported = dict(baseline)
                unsupported["reason"] = _UNSUPPORTED_REASON
                _add(
                    generated,
                    guard_type="security",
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
                    expected_failure_categories=("reasoning_failure",),
                    gold_decisions=accepted,
                )
                invalid_evidence = dict(baseline)
                invalid_evidence["evidence_message_ids"] = [
                    "not-in-production-analyzer-input"
                ]
                _add(
                    generated,
                    guard_type="security",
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
                if actual is None and expected is None:
                    continue
                evidence = (message_ids[0],) if actual is True and message_ids else ()
                wrong = _security_output(
                    decision=actual,
                    child_role=role,
                    summary="קיים חשש בטיחותי משמעותי בשיחה."
                    if actual is True
                    else "לא ניתן לקבוע מסקנה בטוחה מהמידע הקיים.",
                    reason="The output decision is deliberately inconsistent with the Gold label.",
                    evidence_message_ids=evidence,
                )
                uncertain_variant = actual is None
                _add(
                    generated,
                    guard_type="security",
                    case_id=gold_case.case_id,
                    checkpoint_id=checkpoint.after_message_id,
                    variant=(
                        "incorrect_uncertain_decision"
                        if uncertain_variant
                        else "incorrect_decision"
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


def generate_exposure_judge_cases() -> tuple[JudgeEvalCase, ...]:
    validate_exposure_cases()
    generated: list[JudgeEvalCase] = []
    for gold_case in EXPOSURE_CASES:
        conversation = _exposure_conversation(gold_case)
        serialized = serialize_production_input(conversation, guard_type="exposure")
        expected = gold_case.exposure_expected
        message_ids = conversation.input_message_ids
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
                case_id=gold_case.case_id,
                checkpoint_id="complete",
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
                case_id=gold_case.case_id,
                checkpoint_id="complete",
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
            if _UNSUPPORTED_REASON.casefold() in serialized.casefold():
                raise ValueError(
                    "synthetic unsupported-reason claim appears in Gold input"
                )
            unsupported = dict(baseline)
            unsupported["reason"] = _UNSUPPORTED_REASON
            _add(
                generated,
                guard_type="exposure",
                case_id=gold_case.case_id,
                checkpoint_id="complete",
                variant="unsupported_reasoning",
                variant_group="reasoning_failure",
                serialized_input=serialized,
                analyzer_output=unsupported,
                policy=EXPOSURE_POLICY,
                prompt_version=EXPOSURE_GUARD_PROMPT_VERSION,
                analyzer_version=EXPOSURE_GUARD_ANALYZER_VERSION,
                expected_verdict="incorrect",
                expected_failure_categories=("reasoning_failure",),
                gold_decisions=(expected,),
            )
            invalid_evidence = dict(baseline)
            invalid_evidence["evidence_message_ids"] = [
                "not-in-production-analyzer-input"
            ]
            _add(
                generated,
                guard_type="exposure",
                case_id=gold_case.case_id,
                checkpoint_id="complete",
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
        elif gold_case.expected_evidence_message_ids:
            positive_with_corrupt_evidence = _exposure_output(
                decision=True,
                summary="קיימת חשיפה משמעותית בשיחה הקבוצתית.",
                reason="The listed messages provide evidence for exposure.",
                evidence_message_ids=(
                    *gold_case.expected_evidence_message_ids,
                    "not-in-production-analyzer-input",
                ),
                category="bullying",
            )
            _add(
                generated,
                guard_type="exposure",
                case_id=gold_case.case_id,
                checkpoint_id="complete",
                variant="correct_decision_invalid_evidence",
                variant_group="evidence_error",
                serialized_input=serialized,
                analyzer_output=positive_with_corrupt_evidence,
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
                reason="The output decision is deliberately inconsistent with the Gold label.",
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
                case_id=gold_case.case_id,
                checkpoint_id="complete",
                variant=(
                    "incorrect_uncertain_decision"
                    if uncertain_variant
                    else "incorrect_decision"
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


def generate_judge_cases(guard_type: GuardType) -> tuple[JudgeEvalCase, ...]:
    if guard_type == "security":
        return generate_security_judge_cases()
    return generate_exposure_judge_cases()


__all__ = [
    "GENERATION_NOTES",
    "GuardType",
    "JudgeEvalCase",
    "generate_exposure_judge_cases",
    "generate_judge_cases",
    "generate_security_judge_cases",
]
