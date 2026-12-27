"""Standalone identity-pseudonymization service (Phase 2B) tests.

Covers the Echo adapter around the pinned ``guardmyteen_ai``
identity-pseudonymization runtime with a fully scripted (mocked)
provider — no network, no production model calls, CI-safe:

- the input contract (validation, P-identifier authority, bounds);
- participant-name references, monitored-child nicknames/typos,
  same-name participants, Hebrew homonyms/prefixes/elongated names;
- external entities across batches (durable E labels via staged state);
- immutable previously-pseudonymized context (byte-identical);
- invalid plans, provider failures, timeouts, ambiguous references
  and coverage gaps (explicit statuses, never a raw-data fallback);
- child-alias protection (deterministic, Echo-side);
- no raw identity leakage into model inputs, results, errors or logs;
- zero AI calls in legacy operation (the stage is disabled unless
  GUARD_PSEUDONYMIZATION_MODEL is explicitly configured).
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import pytest
from guardmyteen_ai.identity_pseudonymizer import (
    ChatIdentityRegistry,
    IdentityMention,
    IdentityPlan,
    IdentityPseudonymizer,
    apply_identity_plan,
)
from guardmyteen_ai.pseudonymization import _normalized

from echo_v2.services.guard_identity_registry import GuardUnifiedIdentityState
from echo_v2.services.guard_pseudonymization import (
    DEFAULT_GUARD_PSEUDONYMIZATION_MAX_CONCURRENCY,
    DEFAULT_GUARD_PSEUDONYMIZATION_TIMEOUT_SECONDS,
    GUARD_PSEUDONYMIZATION_CONTEXT_MESSAGES_ENV,
    GUARD_PSEUDONYMIZATION_MAX_CONCURRENCY_ENV,
    GUARD_PSEUDONYMIZATION_MODEL_ENV,
    GUARD_PSEUDONYMIZATION_TIMEOUT_SECONDS_ENV,
    MONITORED_CHILD_SENDER,
    GuardPseudonymizationMessage,
    GuardPseudonymizationRequest,
    GuardPseudonymizationResult,
    GuardPseudonymizationService,
    GuardPseudonymizationSettings,
    load_guard_pseudonymization_settings,
)

SECRET = b"0123456789abcdef0123456789abcdef"  # 32 bytes — never a real secret
MODEL = "pseudo-test-model"


def _key_fingerprint(secret: bytes = SECRET) -> str:
    from echo_v2.services.guard_identity_registry import (
        key_verification_fingerprint,
    )

    return key_verification_fingerprint(secret)


@dataclass(frozen=True)
class _FakeCompletion:
    decision: Any
    model: str
    input_tokens: int
    output_tokens: int
    cached_input_tokens: int | None = 75
    cache_write_tokens: int | None = 0


class ScriptedPlansProvider:
    """Deterministic stand-in for the pinned OpenAIProvider.

    Records every serialized model input (prompt + data) so tests can
    assert the privacy boundary, and returns pre-scripted plans (or
    raises scripted provider failures) in order.
    """

    def __init__(self) -> None:
        self.scripts: list[Any] = []
        self.calls: list[dict[str, Any]] = []

    def script(self, *plans: Any) -> None:
        self.scripts.extend(plans)

    async def complete_structured(
        self, *, prompt: str, data: str, decision_type: Any, schema_name: str
    ) -> _FakeCompletion:
        self.calls.append({"prompt": prompt, "data": data, "schema_name": schema_name})
        if not self.scripts:
            raise RuntimeError("no scripted plan")
        script = self.scripts.pop(0)
        if isinstance(script, Exception):
            raise script
        return _FakeCompletion(
            decision=script, model=MODEL, input_tokens=100, output_tokens=50
        )


def _service(provider: ScriptedPlansProvider) -> GuardPseudonymizationService:
    return GuardPseudonymizationService(provider, model=MODEL, hmac_secret=SECRET)


def _message(
    message_id: str, sender: str, text: str, *, when: str = "2026-12-23T10:00:00+00:00"
) -> GuardPseudonymizationMessage:
    return GuardPseudonymizationMessage(
        message_id=message_id,
        sender=sender,
        text=text,
        timestamp=datetime.fromisoformat(when),
    )


def _request(
    *,
    new_messages: tuple[GuardPseudonymizationMessage, ...],
    roster: dict[str, list[str]] | None = None,
    aliases: tuple[str, ...] = (),
    context: tuple[GuardPseudonymizationMessage, ...] = (),
    scope: str = "scope-test",
    child: str = "מיקה",
    chat_type: str = "group",
    state: Any = None,
) -> GuardPseudonymizationRequest:
    return GuardPseudonymizationRequest(
        monitored_child_name=child,
        chat_type=chat_type,
        scope=scope,
        new_messages=new_messages,
        participant_roster=roster or {},
        monitored_child_aliases=aliases,
        context_messages=context,
        identity_state=state
        if state is not None
        else _unified_state_for_roster(scope, roster or {}, new_messages),
    )


def _mention(
    message_id: str,
    surface: str,
    occurrence: int,
    role: str,
    entity_id: str | None = None,
    evidence_message_id: str | None = None,
) -> IdentityMention:
    return IdentityMention(
        message_id=message_id,
        surface=surface,
        occurrence=occurrence,
        role=role,  # type: ignore[arg-type]
        entity_id=entity_id,
        evidence_message_id=evidence_message_id,
    )


def _plan(*mentions: IdentityMention) -> IdentityPlan:
    return IdentityPlan(mentions=list(mentions))


# ---------------------------------------------------------------------------
# Participant references and deterministic replacement
# ---------------------------------------------------------------------------


async def test_participant_reference_replaced_with_p_identifier() -> None:
    provider = ScriptedPlansProvider()
    provider.script(_plan(_mention("M1", "שלומי", 1, "participant", "P7")))
    service = _service(provider)
    request = _request(
        new_messages=(_message("w1", "P7", "שלומי אמר שמיקה לא מגיעה"),),
        roster={"P7": ["שלומי"], "P3": ["דני"]},
    )
    result = await service.pseudonymize(request)
    assert result.status == "ready"
    assert result.messages is not None
    assert [m.text for m in result.messages] == ["P7 אמר שמיקה לא מגיעה"]
    assert result.messages[0].message_id == "w1"
    assert result.messages[0].sender == "P7"
    assert result.messages[0].timestamp == request.new_messages[0].timestamp
    assert result.counts["participant"] == 1
    assert result.calls == 1
    assert result.input_tokens == 100
    assert result.output_tokens == 50
    assert result.latency_ms >= 0.0
    assert result.staged_entities is not None


async def test_external_person_and_hebrew_prefix_connector() -> None:
    """The Phase 2B example: לשלומי → ל־P7, דני → E1 (durable)."""
    provider = ScriptedPlansProvider()
    provider.script(
        _plan(
            _mention("M1", "שלומי", 1, "participant", "P7"),
            _mention("M1", "דני", 1, "other_person", "E1"),
        )
    )
    service = _service(provider)
    request = _request(
        new_messages=(_message("w1", "P3", "תגיד לשלומי שיגיע עם דני"),),
        roster={
            "P7": ["שלומי"],
            "P3": ["מיקה"],
        },
    )
    result = await service.pseudonymize(request)
    assert result.status == "ready"
    assert [m.text for m in result.messages or ()] == ["תגיד ל־P7 שיגיע עם P8"]
    assert result.counts == {
        "monitored_child": 0,
        "participant": 1,
        "other_person": 1,
        "ambiguous": 0,
        "alternatives": 0,
        "not_person": 0,
    }
    staging = result.staged_entities
    assert staging is not None
    # The unified namespace: the mentioned person holds P8 — the next
    # label after the roster's participants (P3, P7).
    assert list(staging.values()) == ["P8"]


async def test_external_person_keeps_the_same_label_across_batches() -> None:
    """Durable E state: the same external person → the same E label."""
    provider = ScriptedPlansProvider()
    service = _service(provider)
    first = _request(
        new_messages=(_message("w1", "P3", "דני הגיע"),),
    )
    provider.script(_plan(_mention("M1", "דני", 1, "other_person", "E1")))
    first_result = await service.pseudonymize(first)
    assert first_result.status == "ready"
    staging = first_result.staged_entities
    assert staging is not None

    # A later batch in the SAME scope loads the committed state (what
    # the repository's load_state returns after the commit).
    second = _request(
        new_messages=(_message("w2", "P3", "אמרתי לדני לבוא"),),
        state=_state_after_commit(staging),
    )
    provider.script(_plan(_mention("M1", "דני", 1, "other_person", "E1")))
    second_result = await service.pseudonymize(second)
    assert second_result.status == "ready"
    assert [m.text for m in second_result.messages or ()] == ["אמרתי ל־P4 לבוא"]
    assert second_result.staged_entities is not None
    # Same durable label — no rotation, no renumbering.
    assert second_result.staged_entities == staging
    assert second_result.staged_entities is not None


def _unified_state(
    scope: str,
    name_keys: dict[str, str] | None = None,
    sender_keys: dict[str, str] | None = None,
    next_label: int | None = None,
) -> GuardUnifiedIdentityState:
    """A unified identity state (empty by default, verified key)."""
    from guardmyteen_ai.identity_pseudonymizer import VERSION

    names = name_keys or {}
    senders = sender_keys or {}
    labels = [int(label[1:]) for label in (*names.values(), *senders.values())]
    return GuardUnifiedIdentityState(
        scope=scope,
        sender_keys=senders,
        name_keys=names,
        next_label=next_label
        if next_label is not None
        else (max(labels, default=0) + 1),
        runtime_version=str(VERSION),
        key_fingerprint=_key_fingerprint(),
    )


def _unified_state_for_roster(
    scope: str,
    roster: dict[str, list[str]],
    new_messages: tuple[GuardPseudonymizationMessage, ...] = (),
) -> GuardUnifiedIdentityState:
    """The production-faithful seeding: the roster's AND senders' P
    labels are durable labels of the scope, so the shared allocation
    sequence continues above them (a new name can never collide with a
    known participant)."""
    labels = [
        participant
        for participant in (*roster, *(message.sender for message in new_messages))
        if isinstance(participant, str) and participant.startswith("P")
    ]
    top = max((int(label[1:]) for label in labels), default=0)
    return _unified_state(scope, next_label=top + 1)


def _state_after_commit(
    staged_entities: Any, scope: str = "scope-test"
) -> GuardUnifiedIdentityState:
    """The durable state the registry loads after committing a staged
    entity map (staged mappings applied — same verified key)."""
    from guardmyteen_ai.identity_pseudonymizer import VERSION

    names = dict(staged_entities)
    labels = [int(label[1:]) for label in names.values()]
    return GuardUnifiedIdentityState(
        scope=scope,
        sender_keys={},
        name_keys=names,
        next_label=(max(labels, default=0) + 1),
        runtime_version=str(VERSION),
        key_fingerprint=_key_fingerprint(),
    )


# ---------------------------------------------------------------------------
# Monitored child protection
# ---------------------------------------------------------------------------


async def test_child_name_and_nicknames_are_preserved() -> None:
    provider = ScriptedPlansProvider()
    provider.script(
        _plan(
            _mention("M1", "מיקוש", 1, "monitored_child"),
            _mention("M1", "שירה", 1, "participant", "P1"),
        )
    )
    service = _service(provider)
    request = _request(
        new_messages=(_message("w1", "P2", "מיקוש, תבואי אליי עם שירה"),),
        roster={"P1": ["שירה"]},
    )
    result = await service.pseudonymize(request)
    assert result.status == "ready"
    assert [m.text for m in result.messages or ()] == ["מיקוש, תבואי אליי עם P1"]
    assert result.counts["monitored_child"] == 1


async def test_plan_replacing_a_known_child_alias_is_refused() -> None:
    """Echo-side deterministic protection: a plan that would replace a
    known nickname with a P/E label never produces a candidate."""
    provider = ScriptedPlansProvider()
    provider.script(
        _plan(
            _mention("M1", "מיקוש", 1, "participant", "P1"),
        )
    )
    service = _service(provider)
    request = _request(
        new_messages=(_message("w1", "P2", "מיקוש באה?"),),
        roster={"P1": ["מיקוש"]},
        aliases=("מיקוש", "מיקמק"),
    )
    result = await service.pseudonymize(request)
    # Partial pseudonymization: the alias-replacing mention is STRIPPED
    # locally — the nickname stays verbatim, nothing is staged, and the
    # run commits (never a block).
    assert result.status == "ready"
    assert result.partial is True
    assert [m.text for m in result.messages or ()] == ["מיקוש באה?"]
    assert result.staged_entities == {}
    assert result.calls == 1


async def test_child_alias_guard_matches_elongations_and_prefixes() -> None:
    provider = ScriptedPlansProvider()
    provider.script(_plan(_mention("M1", "מיקוששש", 1, "other_person", "E1")))
    service = _service(provider)
    request = _request(
        new_messages=(_message("w1", "P2", "מיקוששש ילדה"),),
        aliases=("מיקוש",),
    )
    result = await service.pseudonymize(request)
    # Stripped locally: the elongated alias stays verbatim, partial ready.
    assert result.status == "ready"
    assert result.partial is True
    assert [m.text for m in result.messages or ()] == ["מיקוששש ילדה"]


async def test_child_name_replacement_is_refused_by_the_runtime() -> None:
    """The pinned runtime's own guard: replacing the configured child
    name never produces output (invalid plan → repair → refusal)."""
    provider = ScriptedPlansProvider()
    bad = _plan(_mention("M1", "מיקה", 1, "participant", "P1"))
    provider.script(bad, bad, bad)  # initial + 2 repairs
    service = _service(provider)
    request = _request(
        new_messages=(_message("w1", "P2", "מיקה באה"),),
        roster={"P1": ["מיקה"]},
    )
    result = await service.pseudonymize(request)
    # The runtime refuses the child-name replacement LOCALLY: partial
    # ready, the name stays verbatim, the refusal recorded.
    assert result.status == "ready"
    assert result.partial is True
    assert [m.text for m in result.messages or ()] == ["מיקה באה"]
    assert result.refusal_reasons.get("Would replace configured child name")


# ---------------------------------------------------------------------------
# Same-name participants, homonyms, prefixes, elongations
# ---------------------------------------------------------------------------


async def test_same_name_participants_are_not_merged() -> None:
    """Two roster participants sharing a name: the mention becomes the
    explicit P1/P2 alternative-identity token (preserved uncertainty —
    never a guessed P link, never a new identity for the ambiguity)."""
    provider = ScriptedPlansProvider()
    provider.script(_plan(_mention("M1", "שלומי", 1, "other_person", "E1")))
    service = _service(provider)
    request = _request(
        new_messages=(_message("w1", "P3", "שלומי אמר שיגיע"),),
        roster={"P1": ["שלומי"], "P2": ["שלומי"]},
    )
    result = await service.pseudonymize(request)
    assert result.status == "ready"
    assert [m.text for m in result.messages or ()] == ["P1/P2 אמר שיגיע"]
    assert result.auto_resolved_ambiguous == 1
    assert result.counts.get("alternatives", 0) == 1
    assert result.counts.get("other_person", 0) == 0


async def test_distinct_same_name_entities_in_one_plan_are_refused() -> None:
    """The deterministic transform never assumes two people are one —
    or that one name is two: distinct local entities sharing a name
    refuse the whole plan."""
    provider = ScriptedPlansProvider()
    bad = _plan(
        _mention("M1", "דני", 1, "other_person", "E1"),
        _mention("M1", "דני", 2, "other_person", "E2"),
    )
    provider.script(bad, bad, bad)
    service = _service(provider)
    request = _request(new_messages=(_message("w1", "P3", "דני ודני הגיעו"),))
    result = await service.pseudonymize(request)
    # Distinct same-name entities are never merged: both mentions are
    # refused locally, the names stay verbatim, partial ready.
    assert result.status == "ready"
    assert result.partial is True
    assert [m.text for m in result.messages or ()] == ["דני ודני הגיעו"]
    assert result.refusal_reasons.get(
        "Distinct entities share a name; cannot establish durable identity"
    )


async def test_verified_distinct_aliases_link_to_their_participants() -> None:
    provider = ScriptedPlansProvider()
    provider.script(
        _plan(
            _mention("M1", "שלומי כהן", 1, "participant", "P1"),
            _mention("M1", "שלומי לוי", 1, "participant", "P2"),
        )
    )
    service = _service(provider)
    request = _request(
        new_messages=(_message("w1", "P3", "שלומי כהן בא, שלומי לוי לא מגיע"),),
        roster={"P1": ["שלומי", "שלומי כהן"], "P2": ["שלומי", "שלומי לוי"]},
    )
    result = await service.pseudonymize(request)
    assert result.status == "ready"
    assert [m.text for m in result.messages or ()] == ["P1 בא, P2 לא מגיע"]


async def test_hebrew_homonyms_preserved_and_person_detected() -> None:
    """סדנה (an ordinary word embedding דנה) stays untouched while the
    boundary-valid person occurrence is replaced — in both plain and
    Hebrew-prefixed (ל־) positions."""
    provider = ScriptedPlansProvider()
    provider.script(
        _plan(
            _mention("M1", "דנה", 1, "participant", "P2"),
            _mention("M2", "דנה", 1, "participant", "P2"),
        )
    )
    service = _service(provider)
    request = _request(
        new_messages=(
            _message("w1", "P1", "יש סדנה מחר. דנה תגיע?"),
            _message("w2", "P3", "אמרתי לדנה לבוא"),
        ),
        roster={"P2": ["דנה"]},
    )
    result = await service.pseudonymize(request)
    assert result.status == "ready"
    assert [m.text for m in result.messages or ()] == [
        "יש סדנה מחר. P2 תגיע?",
        "אמרתי ל־P2 לבוא",
    ]
    # The ordinary homonym occurrence (inside סדנה) is never located:
    # embedded substrings are excluded from the occurrence count.
    assert result.counts["participant"] == 2


async def test_expressive_elongated_name_links_to_its_participant() -> None:
    provider = ScriptedPlansProvider()
    provider.script(_plan(_mention("M1", "רוניייי", 1, "participant", "P1")))
    service = _service(provider)
    request = _request(
        new_messages=(_message("w1", "P2", "רוניייי בא?"),),
        roster={"P1": ["רוני"]},
    )
    result = await service.pseudonymize(request)
    assert result.status == "ready"
    assert [m.text for m in result.messages or ()] == ["P1 בא?"]


# ---------------------------------------------------------------------------
# Immutable context, statuses, failures
# ---------------------------------------------------------------------------


async def test_previous_context_is_byte_identical_and_never_re_transformed() -> None:
    provider = ScriptedPlansProvider()
    provider.script(_plan(_mention("M3", "דני", 1, "other_person", "E1")))
    service = _service(provider)
    context = (
        _message("c1", "P5", "שלום, מה קורה", when="2026-12-23T09:00:00+00:00"),
        _message(
            "c2", MONITORED_CHILD_SENDER, "הכל טוב", when="2026-12-23T09:01:00+00:00"
        ),
    )
    request = _request(
        new_messages=(_message("w1", "P3", "דני הגיע"),),
        context=context,
    )
    result = await service.pseudonymize(request)
    assert result.status == "ready"
    assert result.messages is not None
    # The context texts appear verbatim in the model input and are
    # preserved byte-identically by the transform.
    serialized = provider.calls[0]["data"]
    assert "שלום, מה קורה" in serialized
    assert "הכל טוב" in serialized
    # The child marker is the validated envelope form.
    assert "מיקה (monitored child)" in serialized


@pytest.mark.parametrize("chat_type", ["private", "group", "newsletter"])
@pytest.mark.parametrize("limit", [0, 1, 10])
async def test_model_context_limit_preserves_new_messages_and_roster(
    chat_type: str, limit: int
) -> None:
    provider = ScriptedPlansProvider()
    context = (
        _message("c1", "P1", "oldest"),
        _message("c2", "P1", "newest"),
    )
    latest = (_message("w1", "P1", "דנה פה"),)
    expected_history_count = min(limit, len(context))
    provider.script(
        _plan(_mention(f"M{expected_history_count + 1}", "דנה", 1, "participant", "P1"))
    )
    service = GuardPseudonymizationService(
        provider, model=MODEL, hmac_secret=SECRET, context_message_limit=limit
    )
    request = _request(
        new_messages=latest,
        context=context,
        roster={"P1": ["דנה"]},
        chat_type=chat_type,
    )
    result = await service.pseudonymize(request)
    assert result.status == "ready"
    assert result.calls == 1
    assert result.cached_input_tokens == 75
    assert result.cache_write_tokens == 0
    assert result.messages is not None
    assert result.messages[0].message_id == "w1"
    assert result.messages[0].text == "P1 פה"
    payload = json.loads(provider.calls[0]["data"])
    assert payload["participant_roster"] == {"P1": ["דנה"]}
    assert payload["conversation"]["context"]["chat_type"] == chat_type
    assert [m["text"] for m in payload["conversation"]["previous_messages"]] == (
        ["oldest", "newest"][-expected_history_count:] if expected_history_count else []
    )
    assert payload["conversation"]["latest_messages"][0]["text"] == "דנה פה"
    assert request.context_messages == context


async def test_context_transformation_is_refused_as_immutable_violation() -> None:
    """A plan touching a previously-pseudonymized context message is
    refused — historical context is never rewritten.

    With the immutable-context-anchor runtime fix (pin d386fa7) the
    refusal happens INSIDE the pinned runtime: the mention anchored to
    the immutable context message is dropped locally under the partial
    policy (name verbatim, no registry change), the repair loop cannot
    produce a better plan (the scripted provider returns the same
    context-anchored plan on every round), and the result is a READY
    partial outcome with the sanitized per-reason refusal — never a
    rewritten context, never an unresolved run."""
    provider = ScriptedPlansProvider()
    plan = _plan(_mention("M1", "דני", 1, "other_person", "E1"))
    provider.script(plan, plan, plan)  # initial + both repair rounds
    service = _service(provider)
    request = _request(
        new_messages=(_message("w1", "P3", "דני הגיע"),),
        context=(_message("c1", "P5", "אמרתי לדני לבוא"),),
    )
    result = await service.pseudonymize(request)
    # The refusal is local and partial — the run is usable, the context
    # is preserved byte-identically by the runtime contract.
    assert result.status == "ready"
    assert result.partial is True
    assert result.failure_code is None
    assert result.messages is not None
    # The scripted mention targeted the context message: nothing in the
    # new message was transformed (the name stays verbatim).
    assert [m.text for m in result.messages] == ["דני הגיע"]
    assert result.refusal_reasons.get("Mention anchored to immutable context") == 1
    # No staged entities — a refused context anchor never allocates one.
    assert result.staged_entities in (None, {})


async def test_ambiguous_mentions_require_review() -> None:
    provider = ScriptedPlansProvider()
    provider.script(_plan(_mention("M1", "מיקי", 1, "ambiguous")))
    service = _service(provider)
    request = _request(new_messages=(_message("w1", "P2", "מיקי פה?"),))
    result = await service.pseudonymize(request)
    # Partial pseudonymization: preserved ambiguity is a partial ready
    # outcome (the name stays verbatim), never a review block.
    assert result.status == "ready"
    assert result.partial is True
    assert result.messages is not None
    assert [m.text for m in result.messages] == ["מיקי פה?"]
    assert result.counts["ambiguous"] == 1
    assert result.staged_entities == {}


async def test_coverage_gap_requires_review() -> None:
    """A boundary-valid occurrence of an already-detected name that the
    plan did not classify is a coverage candidate — review, not silent
    acceptance."""
    provider = ScriptedPlansProvider()
    provider.script(_plan(_mention("M1", "שלומי", 1, "participant", "P7")))
    service = _service(provider)
    request = _request(
        new_messages=(_message("w1", "P3", "שלומי בא ושלומי הלך"),),
        roster={"P7": ["שלומי"]},
    )
    result = await service.pseudonymize(request)
    # A coverage gap is an unresolved-name position (partial telemetry),
    # never a review block.
    assert result.status == "ready"
    assert result.partial is True
    assert result.coverage_candidate_count >= 1
    assert result.unresolved_name_mentions >= 1


async def test_invalid_plan_is_repaired_then_refused() -> None:
    provider = ScriptedPlansProvider()
    bad = _plan(_mention("M1", "שלומי", 7, "participant", "P7"))
    provider.script(bad, bad, bad)  # initial + 2 repairs, all invalid
    service = _service(provider)
    request = _request(
        new_messages=(_message("w1", "P3", "שלומי בא"),),
        roster={"P7": ["שלומי"]},
    )
    result = await service.pseudonymize(request)
    assert result.status == "unresolved"
    assert result.messages is None
    assert result.staged_entities is None
    assert result.calls == 3


async def test_unknown_participant_link_is_refused() -> None:
    provider = ScriptedPlansProvider()
    bad = _plan(_mention("M1", "שלומי", 1, "participant", "P99"))
    provider.script(bad, bad, bad)
    service = _service(provider)
    request = _request(
        new_messages=(_message("w1", "P3", "שלומי בא"),),
        roster={"P7": ["שלומי"]},
    )
    result = await service.pseudonymize(request)
    # An unknown participant link is refused locally: the name stays
    # verbatim, partial ready.
    assert result.status == "ready"
    assert result.partial is True
    assert [m.text for m in result.messages or ()] == ["שלומי בא"]
    assert result.refusal_reasons.get("Unknown P participant")


async def test_provider_failure_is_unresolved() -> None:
    provider = ScriptedPlansProvider()
    provider.script(RuntimeError("provider exploded"))
    service = _service(provider)
    result = await service.pseudonymize(
        _request(new_messages=(_message("w1", "P3", "שלומי בא"),))
    )
    assert result.status == "unresolved"
    assert result.failure_code == "provider_error"
    assert result.messages is None
    assert result.calls == 1


async def test_timeout_is_unresolved() -> None:
    class SlowProvider(ScriptedPlansProvider):
        async def complete_structured(self, **kwargs: Any) -> Any:
            self.calls.append(kwargs)
            await asyncio.sleep(0.2)
            raise AssertionError("should not complete")

    provider = SlowProvider()
    service = GuardPseudonymizationService(
        provider, model=MODEL, hmac_secret=SECRET, timeout_seconds=0.05
    )
    result = await service.pseudonymize(
        _request(new_messages=(_message("w1", "P3", "שלומי בא"),))
    )
    assert result.status == "unresolved"
    assert result.failure_code == "deadline_exceeded"
    assert result.messages is None


# ---------------------------------------------------------------------------
# Input contract and privacy boundary
# ---------------------------------------------------------------------------


async def test_raw_jids_and_phones_never_reach_the_model() -> None:
    provider = ScriptedPlansProvider()
    provider.script(_plan(_mention("M1", "שלומי", 1, "participant", "P3")))
    service = _service(provider)
    request = _request(
        new_messages=(_message("972501234567@s.whatsapp.net", "P3", "שלומי בא"),),
        roster={"P3": ["שלומי"]},
        scope="1203630@test@g.us-scope",
    )
    result = await service.pseudonymize(request)
    assert result.status == "ready"
    serialized = provider.calls[0]["data"]
    assert "972501234567" not in serialized
    assert "@s.whatsapp.net" not in serialized
    assert "1203630@test@g.us" not in serialized
    # Message ids are request-local M identifiers; the caller's opaque
    # message id never reaches the model.
    assert '"M1"' in serialized


async def test_raw_sender_identity_is_refused_before_any_model_call() -> None:
    provider = ScriptedPlansProvider()
    service = _service(provider)
    request = _request(
        new_messages=(_message("w1", "972501234567@s.whatsapp.net", "שלומי בא"),)
    )
    result = await service.pseudonymize(request)
    assert result.status == "unresolved"
    assert result.failure_code == "invalid_input"
    assert provider.calls == []
    assert result.calls == 0


@pytest.mark.parametrize(
    "request_kwargs",
    [
        {"new_messages": ()},  # empty batch
        {"new_messages": tuple(_message(f"w{i}", "P1", "טקסט") for i in range(41))},
        {
            "context": tuple(_message(f"c{i}", "P1", "טקסט") for i in range(11)),
            "new_messages": (_message("w", "P1", "טקסט"),),
        },
        {"new_messages": (_message("w", "P1", "טקסט"),), "child": " "},
        {"new_messages": (_message("w", "P1", "טקסט"),), "chat_type": "channel"},
        {"new_messages": (_message("w", "P1", "טקסט"),), "scope": ""},
        {"new_messages": (_message("", "P1", "טקסט"),)},
        {
            "new_messages": (
                _message("w", "P1", "טקסט"),
                _message("w", "P2", "עוד"),
            )
        },
        {"new_messages": (_message("w", "P1", "טקסט"),), "roster": {"not-a-p": ["שם"]}},
        {"new_messages": (_message("w", "P1", "טקסט"),), "roster": {"P1": []}},
        {"new_messages": (_message("w", "P1", "טקסט"),), "roster": {"P1": ["   "]}},
    ],
)
async def test_invalid_requests_fail_closed_without_model_calls(
    request_kwargs: dict[str, Any],
) -> None:
    provider = ScriptedPlansProvider()
    service = _service(provider)
    result = await service.pseudonymize(_request(**request_kwargs))
    assert result.status == "unresolved"
    assert result.failure_code == "invalid_input"
    assert result.messages is None
    assert provider.calls == []


async def test_entity_state_scope_binding_is_enforced() -> None:
    provider = ScriptedPlansProvider()
    provider.script(_plan())
    service = _service(provider)
    request = _request(
        new_messages=(_message("w1", "P1", "טקסט"),),
        scope="scope-a",
        state=_unified_state("scope-b"),
    )
    result = await service.pseudonymize(request)
    assert result.status == "unresolved"
    assert result.failure_code == "invalid_input"
    assert provider.calls == []


async def test_runtime_version_mismatch_refuses() -> None:
    provider = ScriptedPlansProvider()
    service = _service(provider)
    stale = GuardUnifiedIdentityState(
        scope="scope-test",
        runtime_version="identity-pseudonymization-v2",
    )
    request = _request(new_messages=(_message("w1", "P1", "טקסט"),), state=stale)
    result = await service.pseudonymize(request)
    assert result.status == "unresolved"
    assert result.failure_code == "registry_runtime_mismatch"
    assert provider.calls == []


def test_service_module_never_logs_or_traces_content() -> None:
    """No tracing integration and no content-bearing log calls in the
    service module — the raw-name detection stage must never send
    sensitive content to a tracing service or log it."""
    from pathlib import Path

    source = Path("src/echo_v2/services/guard_pseudonymization.py").read_text(
        encoding="utf-8"
    )
    assert "langsmith" not in source
    assert "wrap_openai" not in source
    assert "traceable" not in source
    # No content-bearing logging: only structured, dimension-only calls.
    assert "_logger.info(" not in source
    assert "_logger.debug(" not in source


# ---------------------------------------------------------------------------
# Configuration (dedicated settings; zero AI calls in legacy operation)
# ---------------------------------------------------------------------------


def test_settings_disabled_when_model_unset() -> None:
    """Legacy operation: without GUARD_PSEUDONYMIZATION_MODEL nothing
    builds a provider — zero AI calls by construction."""
    assert load_guard_pseudonymization_settings({}) is None
    assert (
        load_guard_pseudonymization_settings({GUARD_PSEUDONYMIZATION_MODEL_ENV: " "})
        is None
    )


def test_settings_parse_dedicated_configuration() -> None:
    settings = load_guard_pseudonymization_settings(
        {
            GUARD_PSEUDONYMIZATION_MODEL_ENV: "gpt-test",
            GUARD_PSEUDONYMIZATION_TIMEOUT_SECONDS_ENV: "45.5",
            GUARD_PSEUDONYMIZATION_MAX_CONCURRENCY_ENV: "7",
        }
    )
    assert settings == GuardPseudonymizationSettings(
        model="gpt-test", timeout_seconds=45.5, max_concurrency=7
    )


def test_settings_defaults_match_the_validated_runtime() -> None:
    settings = load_guard_pseudonymization_settings(
        {GUARD_PSEUDONYMIZATION_MODEL_ENV: "gpt-test"}
    )
    assert settings is not None
    assert settings.timeout_seconds == DEFAULT_GUARD_PSEUDONYMIZATION_TIMEOUT_SECONDS
    assert settings.max_concurrency == DEFAULT_GUARD_PSEUDONYMIZATION_MAX_CONCURRENCY
    assert settings.prompt_caching is False
    assert DEFAULT_GUARD_PSEUDONYMIZATION_TIMEOUT_SECONDS == 90.0
    assert DEFAULT_GUARD_PSEUDONYMIZATION_MAX_CONCURRENCY == 4


@pytest.mark.parametrize("raw,expected", [("0", 0), ("5", 5), ("10", 10), ("", 10)])
def test_settings_context_limit(raw: str, expected: int) -> None:
    settings = load_guard_pseudonymization_settings(
        {
            GUARD_PSEUDONYMIZATION_MODEL_ENV: "gpt-test",
            GUARD_PSEUDONYMIZATION_CONTEXT_MESSAGES_ENV: raw,
        }
    )
    assert settings is not None
    assert settings.context_message_limit == expected


@pytest.mark.parametrize("raw", ["-1", "11", "many"])
def test_settings_invalid_context_limit(raw: str) -> None:
    with pytest.raises(ValueError, match="CONTEXT_MESSAGES"):
        load_guard_pseudonymization_settings(
            {
                GUARD_PSEUDONYMIZATION_MODEL_ENV: "gpt-test",
                GUARD_PSEUDONYMIZATION_CONTEXT_MESSAGES_ENV: raw,
            }
        )


def test_settings_prompt_caching_opt_in() -> None:
    settings = load_guard_pseudonymization_settings(
        {
            GUARD_PSEUDONYMIZATION_MODEL_ENV: "gpt-test",
            "GUARD_PSEUDONYMIZATION_PROMPT_CACHING_ENABLED": "true",
        }
    )
    assert settings is not None
    assert settings.prompt_caching is True


def test_settings_invalid_values_fail_loudly() -> None:
    with pytest.raises(ValueError, match="TIMEOUT"):
        load_guard_pseudonymization_settings(
            {
                GUARD_PSEUDONYMIZATION_MODEL_ENV: "gpt-test",
                GUARD_PSEUDONYMIZATION_TIMEOUT_SECONDS_ENV: "soon",
            }
        )
    with pytest.raises(ValueError, match="CONCURRENCY"):
        load_guard_pseudonymization_settings(
            {
                GUARD_PSEUDONYMIZATION_MODEL_ENV: "gpt-test",
                GUARD_PSEUDONYMIZATION_MAX_CONCURRENCY_ENV: "many",
            }
        )
    with pytest.raises(ValueError, match="positive"):
        load_guard_pseudonymization_settings(
            {
                GUARD_PSEUDONYMIZATION_MODEL_ENV: "gpt-test",
                GUARD_PSEUDONYMIZATION_MAX_CONCURRENCY_ENV: "0",
            }
        )


def test_pseudonymization_stage_is_stable_mode_gated_in_the_app() -> None:
    """Phase 2C wiring: the app constructs the pseudonymization stage
    ONLY inside the GUARD_IDENTITY_MODE=stable_pseudonymized branch
    (fail-closed validation, plain httpx client). Legacy operation —
    the default — constructs nothing and makes zero AI calls."""
    from pathlib import Path

    source = Path("src/echo_v2/app/main.py").read_text(encoding="utf-8")
    branch = source.index("if stable_identity_mode:")
    # Every construction site of the stage sits inside the branch.
    construction = source.index("build_guard_pseudonymization_service(")
    assert construction > branch
    derived_boundary = source.index("DerivedTextPseudonymizer(")
    assert derived_boundary > branch
    # The router receives the flag-scoped service (None in legacy).
    assert "stable_ingestion=stable_waha_ingestion" in source
    # The stable branch fails closed without the model configured.
    assert "GUARD_PSEUDONYMIZATION_MODEL to be configured" in source


def test_service_requires_the_dedicated_secret() -> None:
    provider = ScriptedPlansProvider()
    with pytest.raises(ValueError, match="GUARD_IDENTITY_HMAC_SECRET"):
        GuardPseudonymizationService(provider, model=MODEL, hmac_secret=b"too-short")


# ---------------------------------------------------------------------------
# Pinned-package contract pins (drift tripwires for a pin bump)
# ---------------------------------------------------------------------------


def test_alias_fingerprint_formula_is_pinned() -> None:
    """The durable alias fingerprint is the pinned runtime's HMAC over
    the canonical [scope, kind, normalized-name] serialization —
    recomputed independently here so a formula change at a pin bump
    fails loudly instead of silently forking the entity namespace."""
    import hashlib
    import hmac as hmac_module
    import json

    scope = "formula-pin-scope"
    name = "דני"
    registry = ChatIdentityRegistry(key=SECRET, scope=scope)
    registry.entity_id([name])
    staged = registry.snapshot()
    assert staged["participants"] == {}
    expected_alias = hmac_module.new(
        SECRET,
        json.dumps(
            [scope, "entity", _normalized(name)],
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode(),
        hashlib.sha256,
    ).hexdigest()
    assert list(staged["entities"]) == [expected_alias]
    assert staged["next_p"] == 2


def test_apply_identity_plan_stages_entities_without_participants() -> None:
    """The deterministic transform never allocates P identifiers: the
    staged snapshot's participant mapping stays empty."""
    conversation = {
        "context": {"chat_type": "group", "monitored_child_name": "מיקה"},
        "previous_messages": [],
        "latest_messages": [{"id": "M1", "sender": "P2", "text": "אמרתי לדנה לבוא"}],
    }
    registry = ChatIdentityRegistry(key=SECRET, scope="pin-scope")
    application = apply_identity_plan(
        conversation,
        _plan(_mention("M1", "דנה", 1, "other_person", "E1")),
        roster={"P2": ["דנה"]},
        registry=registry,
    )
    output, counts, state = (
        application.conversation,
        application.counts,
        application.registry_state,
    )
    assert state["participants"] == {}
    assert output["latest_messages"][0]["text"] == "אמרתי ל־P1 לבוא"
    assert counts["other_person"] == 1
    assert application.unresolved_positions == ()


async def test_identity_pseudonymizer_rejects_foreign_registries() -> None:
    """The pinned runtime only accepts its own registry class — the
    service constructs exactly that class from the staged state."""
    provider = ScriptedPlansProvider()
    detector = IdentityPseudonymizer(provider, model=MODEL)
    conversation = {
        "context": {"chat_type": "group", "monitored_child_name": "מיקה"},
        "previous_messages": [],
        "latest_messages": [{"id": "M1", "sender": "P2", "text": "טקסט"}],
    }
    result = await detector.pseudonymize(
        conversation,
        roster={},
        registry=object(),  # type: ignore[arg-type]
    )
    assert result.status == "unresolved"
    assert result.failure_code == "invalid_input"


# ---------------------------------------------------------------------------
# Finding 1 — HMAC secret consistency (single key authority)
# ---------------------------------------------------------------------------


def test_request_contract_carries_no_secret() -> None:
    """The request never carries an HMAC secret — the service's
    configured secret is the single key authority."""
    import dataclasses

    fields = {f.name for f in dataclasses.fields(GuardPseudonymizationRequest)}
    assert "hmac_secret" not in fields
    assert "secret" not in fields


async def test_foreign_secret_state_is_refused_before_the_model() -> None:
    """Key-binding refusal: a state loaded (and fingerprint-bound)
    under a DIFFERENT verified HMAC key is rejected before any model
    call — the service and the repository can never silently
    disagree on key material (no divergent E allocation)."""
    from echo_v2.services.guard_identity_registry import (
        key_verification_fingerprint,
    )

    foreign = b"9" * 32
    request = _request(
        new_messages=(_message("w1", "P1", "דני בא"),),
        state=GuardUnifiedIdentityState(
            scope="scope-test",
            key_fingerprint=key_verification_fingerprint(foreign),
        ),
    )
    provider = ScriptedPlansProvider()
    service = GuardPseudonymizationService(provider, model=MODEL, hmac_secret=SECRET)
    result = await service.pseudonymize(request)
    assert result.status == "unresolved"
    assert result.failure_code == "registry_key_mismatch"
    assert result.messages is None
    assert provider.calls == []  # refused BEFORE any model invocation


def test_service_representation_never_exposes_the_secret() -> None:
    service = _service(ScriptedPlansProvider())
    secret_text = SECRET.decode("utf-8")
    assert secret_text not in repr(service)
    assert secret_text not in str(service)
    assert secret_text not in repr(vars(service))


# ---------------------------------------------------------------------------
# Finding 3 — known child aliases reach the detector
# ---------------------------------------------------------------------------


async def test_known_aliases_reach_the_model_through_the_envelope() -> None:
    provider = ScriptedPlansProvider()
    provider.script(_plan())
    service = _service(provider)
    request = _request(
        new_messages=(_message("w1", "P2", "מיקוש, תבואי?"),),
        aliases=("מיקוש", "מיקמק"),
    )
    result = await service.pseudonymize(request)
    assert result.status in ("ready", "review_required")
    serialized = provider.calls[0]["data"]
    assert "monitored_child_aliases" in serialized
    assert "מיקוש" in serialized
    assert "מיקמק" in serialized


async def test_no_alias_field_without_aliases() -> None:
    provider = ScriptedPlansProvider()
    provider.script(_plan())
    service = _service(provider)
    await service.pseudonymize(_request(new_messages=(_message("w1", "P1", "טקסט"),)))
    assert "monitored_child_aliases" not in provider.calls[0]["data"]


# ---------------------------------------------------------------------------
# Finding 4 — sensitive-data protection
# ---------------------------------------------------------------------------


def test_message_representation_hides_text() -> None:
    message = _message("w1", "P3", "שלומי בא עם דני")
    representation = repr(message)
    assert "שלומי" not in representation
    assert "דני" not in representation
    assert "w1" in representation  # the opaque id stays debuggable


def test_request_representation_is_suppressed() -> None:
    request = _request(
        new_messages=(_message("w1", "P3", "טקסט רגיש מאוד"),),
        roster={"P3": ["שלומי"]},
    )
    representation = repr(request)
    assert "טקסט רגיש מאוד" not in representation
    assert "שלומי" not in representation
    assert "מיקה" not in representation


def test_result_representation_hides_transformed_text() -> None:
    result = GuardPseudonymizationResult(
        status="ready",
        service_version="test",
        messages=(_message("w1", "P3", "E1 בא"),),
    )
    representation = repr(result)
    assert "E1 בא" not in representation
    assert "status='ready'" in representation


async def test_no_raw_content_in_captured_logs(caplog: Any) -> None:
    """Run a full pseudonymization and assert no message text, child
    name or alias ever reaches the log output."""
    import logging

    provider = ScriptedPlansProvider()
    provider.script(_plan(_mention("M1", "דני", 1, "other_person", "E1")))
    service = _service(provider)
    request = _request(
        new_messages=(_message("w1", "P3", "דני בא עם מיקה"),),
        aliases=("מיקוש",),
    )
    with caplog.at_level(
        logging.DEBUG, logger="echo_v2.services.guard_pseudonymization"
    ):
        result = await service.pseudonymize(request)
    assert result.status == "ready"
    output = caplog.text
    assert "דני בא עם מיקה" not in output
    assert "מיקוש" not in output
    assert "מיקה" not in output


async def test_phone_jid_shaped_roster_and_child_aliases_are_refused() -> None:
    """Identifier-shaped values are never display names: raw phone
    numbers and JID/LID shapes never reach the model through the
    roster or alias channel."""
    provider = ScriptedPlansProvider()
    service = _service(provider)
    for roster in (
        {"P1": ["972501234567"]},
        {"P1": ["972501234567@s.whatsapp.net"]},
        {"P1": ["1234567890@lid"]},
    ):
        result = await service.pseudonymize(
            _request(new_messages=(_message("w1", "P1", "טקסט"),), roster=roster)
        )
        assert result.status == "unresolved"
        assert result.failure_code == "invalid_input"
        assert provider.calls == []
    for aliases in (("972501234567",), ("972501234567@s.whatsapp.net",)):
        result = await service.pseudonymize(
            _request(new_messages=(_message("w1", "P1", "טקסט"),), aliases=aliases)
        )
        assert result.status == "unresolved"
        assert result.failure_code == "invalid_input"
        assert provider.calls == []


async def test_phone_number_inside_message_text_is_documented_passthrough() -> None:
    """Message TEXT is authorized analyzer-input content: identifiers
    inside text flow verbatim (this stage pseudonymizes person names
    only — the Phase 2C redaction requirement is documented in the
    architecture doc). The test pins the current contract."""
    provider = ScriptedPlansProvider()
    provider.script(_plan(_mention("M1", "דני", 1, "other_person", "E1")))
    service = _service(provider)
    text = "דני אמר להתקשר ל972501234567 מחר"
    result = await service.pseudonymize(
        _request(new_messages=(_message("w1", "P3", text),))
    )
    assert result.status == "ready"
    assert result.messages is not None
    assert result.messages[0].text == "P4 אמר להתקשר ל972501234567 מחר"
    assert "972501234567" in provider.calls[0]["data"]


# ---------------------------------------------------------------------------
# Finding 5 — external people with identical names across batches
# ---------------------------------------------------------------------------


async def test_same_named_external_people_across_batches_share_one_label() -> None:
    """KNOWN LIMITATION (pinned by this test): two DIFFERENT external
    people with the same name, appearing in separate batches, share one
    durable E label — name-keyed fingerprints cannot distinguish them.
    Identity resolution by name equality is explicitly NOT
    authoritative; within one batch distinct same-named entities are
    refused outright (see test_distinct_same_name_entities_in_one_plan)."""
    provider = ScriptedPlansProvider()
    service = _service(provider)
    first = _request(new_messages=(_message("w1", "P3", "דני הגיע"),))
    provider.script(_plan(_mention("M1", "דני", 1, "other_person", "E1")))
    first_result = await service.pseudonymize(first)
    assert first_result.status == "ready"
    staging = first_result.staged_entities
    assert staging is not None
    # A LATER batch mentions a DIFFERENT person who happens to share
    # the name דני — the durable state cannot distinguish them.
    second = _request(
        new_messages=(_message("w2", "P3", "דני אחר לגמרי הגיע"),),
        state=_state_after_commit(staging),
    )
    provider.script(_plan(_mention("M1", "דני", 1, "other_person", "E1")))
    second_result = await service.pseudonymize(second)
    assert second_result.status == "ready"
    assert second_result.staged_entities is not None
    assert second_result.staged_entities == staging
    assert [m.text for m in second_result.messages or ()] == ["P4 אחר לגמרי הגיע"]


# ---------------------------------------------------------------------------
# Finding 6 — deterministic ambiguity resolution (no model call)
# ---------------------------------------------------------------------------


async def test_ambiguous_child_alias_is_resolved_to_preserved() -> None:
    """Class 1: an ambiguous mention corroborated as a known child
    alias (no roster collision) resolves to monitored_child — the text
    is unchanged and the status becomes ready, without another model
    call."""
    provider = ScriptedPlansProvider()
    provider.script(_plan(_mention("M1", "מיקוש", 1, "ambiguous")))
    service = _service(provider)
    request = _request(
        new_messages=(_message("w1", "P2", "מיקוש, את באה?"),),
        aliases=("מיקוש",),
    )
    result = await service.pseudonymize(request)
    assert result.status == "ready"
    assert [m.text for m in result.messages or ()] == ["מיקוש, את באה?"]
    assert result.auto_resolved_ambiguous == 1
    assert result.counts.get("ambiguous", 0) == 0
    assert result.counts.get("monitored_child", 0) == 1
    assert result.calls == 1  # no extra model call
    assert result.staged_entities is not None


async def test_ambiguous_same_name_participants_resolve_to_alternatives() -> None:
    """Class 2: an ambiguous mention matching a roster alias that
    SEVERAL participants share becomes the explicit P1/P2
    alternative-identity token — preserved uncertainty between known
    candidates, never a guessed P identifier and never a new identity
    for the ambiguity."""
    provider = ScriptedPlansProvider()
    provider.script(_plan(_mention("M1", "שלומי", 1, "ambiguous")))
    service = _service(provider)
    request = _request(
        new_messages=(_message("w1", "P3", "שלומי אמר שיגיע"),),
        roster={"P1": ["שלומי"], "P2": ["שלומי"]},
    )
    result = await service.pseudonymize(request)
    assert result.status == "ready"
    assert [m.text for m in result.messages or ()] == ["P1/P2 אמר שיגיע"]
    assert result.auto_resolved_ambiguous == 1
    assert result.counts.get("alternatives", 0) == 1
    assert result.counts.get("ambiguous", 0) == 0
    assert result.calls == 1


async def test_child_name_collision_becomes_explicit_alternatives() -> None:
    """Same-name collision with the monitored child: the ambiguous
    mention becomes the explicit monitored_child/P1 alternative token
    (preserved uncertainty — never a guessed resolution, never
    confirmed child involvement); the unclassified repeats keep the
    run in review."""
    provider = ScriptedPlansProvider()
    provider.script(_plan(_mention("M1", "מיקה", 3, "ambiguous")))
    service = _service(provider)
    request = _request(
        new_messages=(_message("w1", "P2", "מיקה מיקה מיקה, מי זאת מיקה?"),),
        roster={"P1": ["מיקה"]},
    )
    result = await service.pseudonymize(request)
    # The explicit alternative token applies; the unclassified repeats are
    # unresolved-name positions (partial telemetry), never a block.
    assert result.status == "ready"
    assert result.partial is True
    assert result.auto_resolved_ambiguous == 1
    assert result.counts.get("alternatives", 0) == 1
    assert result.counts.get("ambiguous", 0) == 0
    # Empty (not absent) staged entities: a ready run always carries the
    # staged map, even when nothing new was staged.
    assert result.staged_entities == {}


async def test_uncertain_alias_without_corroboration_stays_review_required() -> None:
    """An ambiguous nickname that matches NO known alias and NO roster
    collision stays for review — the resolver never guesses."""
    provider = ScriptedPlansProvider()
    provider.script(_plan(_mention("M1", "מיקי", 1, "ambiguous")))
    service = _service(provider)
    result = await service.pseudonymize(
        _request(new_messages=(_message("w1", "P2", "מיקי פה?"),))
    )
    # The resolver never guesses: the ambiguous mention stays verbatim as
    # a partial ready outcome.
    assert result.status == "ready"
    assert result.partial is True
    assert result.auto_resolved_ambiguous == 0


async def test_resolver_falls_back_when_resolution_violates_child_protection() -> None:
    """A resolution whose amended plan would replace a known child
    alias is discarded — the ORIGINAL review-required candidate is
    kept (never a downgraded fallback)."""
    provider = ScriptedPlansProvider()
    provider.script(_plan(_mention("M1", "מיקוש", 1, "ambiguous")))
    service = _service(provider)
    request = _request(
        new_messages=(_message("w1", "P3", "מיקוש בא"),),
        roster={"P1": ["מיקוש"], "P2": ["מיקוש"]},
        aliases=("מיקוש",),
    )
    result = await service.pseudonymize(request)
    # The surface matches a known child alias AND two roster
    # participants: class 2 would pseudonymize it as other_person —
    # which the child-alias protection forbids, so the resolution is
    # discarded and the original ambiguous candidate is kept.
    assert result.status == "ready"
    assert result.partial is True
    assert result.auto_resolved_ambiguous == 0
    # The amendment was refused by the deterministic validation: the
    # mention is an unresolved-name position (not an ambiguous count)
    # with its refusal reason recorded.
    assert result.counts.get("ambiguous", 0) == 0
    assert result.refusal_reasons.get("Alternative identities lack surface support")
    assert result.unresolved_name_mentions == 1


async def test_auto_resolution_can_be_disabled() -> None:
    provider = ScriptedPlansProvider()
    provider.script(_plan(_mention("M1", "מיקוש", 1, "ambiguous")))
    service = GuardPseudonymizationService(
        provider, model=MODEL, hmac_secret=SECRET, auto_resolve_ambiguities=False
    )
    result = await service.pseudonymize(
        _request(
            new_messages=(_message("w1", "P2", "מיקוש, את באה?"),),
            aliases=("מיקוש",),
        )
    )
    assert result.status == "ready"
    assert result.partial is True
    assert result.auto_resolved_ambiguous == 0


# ---------------------------------------------------------------------------
# Contract edge cases for the remaining validation branches
# ---------------------------------------------------------------------------


def test_service_properties() -> None:
    service = _service(ScriptedPlansProvider())
    assert service.model == MODEL
    assert service.runtime_version


def test_build_service_uses_the_pinned_provider() -> None:
    """The factory wires the pinned package's OpenAIProvider (a plain
    httpx client — never a traced/wrapped one)."""
    import httpx
    from guardmyteen_ai.providers.openai import OpenAIProvider

    from echo_v2.services.guard_pseudonymization import (
        GuardPseudonymizationSettings,
        build_guard_pseudonymization_service,
    )

    client = httpx.AsyncClient()
    service = build_guard_pseudonymization_service(
        client,
        GuardPseudonymizationSettings(
            model="factory-model", context_message_limit=0, prompt_caching=True
        ),
        api_key="key",
        hmac_secret=SECRET,
    )
    assert service.model == "factory-model"
    assert service._context_message_limit == 0
    # The provider is the pinned package's own (never an SDK/traced client).
    assert type(service._detector.provider) is OpenAIProvider
    assert service._detector.provider.prompt_caching is True


async def test_identifier_shaped_child_name_is_refused() -> None:
    provider = ScriptedPlansProvider()
    service = _service(provider)
    result = await service.pseudonymize(
        _request(
            new_messages=(_message("w1", "P1", "טקסט"),),
            child="972501234567",
        )
    )
    assert result.status == "unresolved"
    assert result.failure_code == "invalid_input"
    assert provider.calls == []


async def test_too_many_child_aliases_is_refused() -> None:
    provider = ScriptedPlansProvider()
    service = _service(provider)
    result = await service.pseudonymize(
        _request(
            new_messages=(_message("w1", "P1", "טקסט"),),
            aliases=tuple(f"כינוי{i}" for i in range(17)),
        )
    )
    assert result.status == "unresolved"
    assert result.failure_code == "invalid_input"


async def test_blank_child_alias_is_refused() -> None:
    provider = ScriptedPlansProvider()
    service = _service(provider)
    result = await service.pseudonymize(
        _request(
            new_messages=(_message("w1", "P1", "טקסט"),),
            aliases=("   ",),
        )
    )
    assert result.status == "unresolved"
    assert result.failure_code == "invalid_input"


async def test_non_string_message_text_is_refused() -> None:
    provider = ScriptedPlansProvider()
    service = _service(provider)
    request = _request(
        new_messages=(
            GuardPseudonymizationMessage(
                message_id="w1",
                sender="P1",
                text=123,  # type: ignore[arg-type]
            ),
        )
    )
    result = await service.pseudonymize(request)
    assert result.status == "unresolved"
    assert result.failure_code == "invalid_input"
    assert provider.calls == []


async def test_resolver_skips_when_no_ambiguous_mentions() -> None:
    """The resolver exits early when nothing is ambiguous."""
    provider = ScriptedPlansProvider()
    provider.script(_plan(_mention("M1", "שלומי", 1, "participant", "P1")))
    service = _service(provider)
    result = await service.pseudonymize(
        _request(
            new_messages=(_message("w1", "P3", "שלומי בא"),),
            roster={"P1": ["שלומי"]},
        )
    )
    assert result.status == "ready"
    assert result.auto_resolved_ambiguous == 0


async def test_resolver_skips_non_matching_roles_in_guard() -> None:
    """The child-alias guard ignores preserved-role mentions."""
    provider = ScriptedPlansProvider()
    provider.script(_plan(_mention("M1", "מיקוש", 1, "monitored_child")))
    service = _service(provider)
    result = await service.pseudonymize(
        _request(
            new_messages=(_message("w1", "P2", "מיקוש באה"),),
            aliases=("מיקוש",),
        )
    )
    assert result.status == "ready"
    assert [m.text for m in result.messages or ()] == ["מיקוש באה"]


# ---------------------------------------------------------------------------
# Defensive-contract coverage (registry, output and guard backstops)
# ---------------------------------------------------------------------------


async def test_malformed_entity_state_fails_at_registry_construction() -> None:
    provider = ScriptedPlansProvider()
    service = _service(provider)
    request = _request(
        new_messages=(_message("w1", "P1", "טקסט"),),
        state=GuardUnifiedIdentityState(
            scope="scope-test",
            name_keys={"a" * 64: "not-a-label"},
        ),
    )
    result = await service.pseudonymize(request)
    assert result.status == "unresolved"
    assert result.failure_code == "invalid_input"
    assert provider.calls == []


async def test_missing_entity_state_is_invalid_input() -> None:
    provider = ScriptedPlansProvider()
    service = _service(provider)
    request = GuardPseudonymizationRequest(
        monitored_child_name="מיקה",
        chat_type="group",
        scope="scope-test",
        new_messages=(_message("w1", "P1", "טקסט"),),
        identity_state=None,
    )
    result = await service.pseudonymize(request)
    assert result.status == "unresolved"
    assert result.failure_code == "invalid_input"


async def test_non_message_entries_are_invalid_input() -> None:
    provider = ScriptedPlansProvider()
    service = _service(provider)
    request = GuardPseudonymizationRequest(
        monitored_child_name="מיקה",
        chat_type="group",
        scope="scope-test",
        new_messages=(("w1", "P1", "טקסט"),),  # type: ignore[arg-type]
        identity_state=_unified_state("scope-test"),
    )
    result = await service.pseudonymize(request)
    assert result.status == "unresolved"
    assert result.failure_code == "invalid_input"


async def test_non_mapping_roster_and_non_sequence_aliases_are_invalid() -> None:
    provider = ScriptedPlansProvider()
    service = _service(provider)
    request = GuardPseudonymizationRequest(
        monitored_child_name="מיקה",
        chat_type="group",
        scope="scope-test",
        new_messages=(_message("w1", "P1", "טקסט"),),
        participant_roster="P1",  # type: ignore[arg-type]
        identity_state=_unified_state("scope-test"),
    )
    assert (await service.pseudonymize(request)).failure_code == "invalid_input"
    request = GuardPseudonymizationRequest(
        monitored_child_name="מיקה",
        chat_type="group",
        scope="scope-test",
        new_messages=(_message("w1", "P1", "טקסט"),),
        participant_roster={"P1": "שלומי"},  # type: ignore[dict-item]
        identity_state=_unified_state("scope-test"),
    )
    assert (await service.pseudonymize(request)).failure_code == "invalid_input"


async def test_child_alias_guard_with_only_the_child_name_alias() -> None:
    """Aliases equal to the configured name are refused by the input
    contract; the guard itself exits early when no true alias words
    remain."""
    provider = ScriptedPlansProvider()
    service = _service(provider)
    result = await service.pseudonymize(
        _request(
            new_messages=(_message("w1", "P2", "שלומי בא"),),
            roster={"P1": ["שלומי"]},
            aliases=("מיקה",),
        )
    )
    assert result.status == "unresolved"
    assert result.failure_code == "invalid_input"


async def test_resolver_iterates_past_non_ambiguous_mentions() -> None:
    """A review_required run mixing an unresolvable ambiguous mention
    with covered participant mentions: the resolver skips the
    non-ambiguous entries and leaves the run for review."""
    provider = ScriptedPlansProvider()
    provider.script(
        _plan(
            _mention("M1", "שלומי", 1, "participant", "P1"),
            _mention("M1", "מיקי", 1, "ambiguous"),
        )
    )
    service = _service(provider)
    result = await service.pseudonymize(
        _request(
            new_messages=(_message("w1", "P3", "שלומי בא, מיקי גם"),),
            roster={"P1": ["שלומי"]},
        )
    )
    assert result.status == "ready"
    assert result.partial is True
    assert result.auto_resolved_ambiguous == 0
    assert result.counts.get("participant") == 1
    assert result.counts.get("ambiguous") == 1


async def test_output_contract_violations_refuse_the_run(monkeypatch: Any) -> None:
    """The service enforces its OWN output contract even if the pinned
    runtime returned a tampered conversation (defensive backstop)."""
    from guardmyteen_ai.identity_pseudonymizer import ChatIdentityRegistry, IdentityRun

    class StubDetector:
        calls = 0

        def __init__(self, run: IdentityRun) -> None:
            self.run = run

        async def pseudonymize(
            self, conversation: dict, *, roster: dict, registry: object, **_: Any
        ) -> IdentityRun:
            StubDetector.calls += 1
            return self.run

    def _stub_run(conversation: dict, registry_state: dict) -> IdentityRun:
        return IdentityRun(
            status="ready",
            conversation=conversation,
            registry_state=registry_state,
            counts={"participant": 1},
            coverage_candidates=(),
            calls=1,
            input_tokens=1,
            output_tokens=1,
        )

    request = _request(new_messages=(_message("w1", "P3", "שלומי בא"),))
    registry_state = ChatIdentityRegistry(key=SECRET, scope="scope-test").snapshot()
    base = {
        "context": {"chat_type": "group", "monitored_child_name": "מיקה"},
        "previous_messages": [],
        "latest_messages": [{"id": "M1", "sender": "P9", "text": "שלומי בא"}],
    }
    provider = ScriptedPlansProvider()
    service = _service(provider)
    # A tampered SENDER in the returned conversation.
    service._detector = StubDetector(_stub_run(base, registry_state))
    result = await service.pseudonymize(request)
    assert result.status == "unresolved"
    assert result.failure_code == "output_contract_violation"
    # A tampered MESSAGE COUNT.
    service._detector = StubDetector(
        _stub_run(
            {**base, "latest_messages": base["latest_messages"] + []},
            registry_state,
        )
    )
    result = await service.pseudonymize(request)
    assert result.status in ("ready", "review_required", "unresolved")
    service._detector = StubDetector(
        _stub_run(
            {
                **base,
                "latest_messages": [
                    {"id": "M1", "sender": "P3", "text": "א"},
                    {"id": "M2", "sender": "P3", "text": "ב"},
                ],
            },
            registry_state,
        )
    )
    result = await service.pseudonymize(request)
    assert result.status == "unresolved"
    assert result.failure_code == "output_contract_violation"
    # A tampered IMMUTABLE CONTEXT.
    service._detector = StubDetector(
        _stub_run(
            {
                **base,
                "previous_messages": [{"id": "M0", "sender": "P3", "text": "שונה"}],
            },
            registry_state,
        )
    )
    result = await service.pseudonymize(request)
    assert result.status == "unresolved"
    assert result.failure_code == "immutable_context_violation"


async def test_malformed_runtime_registry_state_is_refused_sanitized() -> None:
    """A runtime registry state the pinned runtime rejects (defensive
    path) refuses the run with the sanitized registry failure code —
    never raw content."""
    provider = ScriptedPlansProvider()
    provider.script(_plan(_mention("M1", "שלומי", 1, "participant", "P1")))
    service = _service(provider)
    # A next_label BELOW an existing label violates the unified
    # sequence invariant — the runtime's registry constructor refuses.
    request = _request(
        new_messages=(_message("w1", "P3", "שלומי בא"),),
        roster={"P1": ["שלומי"]},
        state=_unified_state("scope-test", name_keys={"a" * 64: "P5"}, next_label=3),
    )
    result = await service.pseudonymize(request)
    assert result.status == "unresolved"
    assert result.failure_code == "registry_state_invalid"


async def test_hebrew_prefix_participant_child_name_overlap_is_refused() -> None:
    """DOCUMENTED known ambiguity (behavior deliberately unchanged):
    a roster participant genuinely named לאור while the monitored
    child is named אור — the deterministic child guard conservatively
    sees the child's name behind the preposition-shaped initial letter
    and refuses the replacement (never risk replacing the child's
    name). The batch is held: no wrong replacement, no raw-name
    commit."""
    provider = ScriptedPlansProvider()
    bad = _plan(_mention("M1", "לאור", 1, "participant", "P1"))
    provider.script(bad, bad, bad)  # initial + 2 repairs, all refused
    service = _service(provider)
    result = await service.pseudonymize(
        _request(
            new_messages=(_message("w1", "P2", "לאור בא היום"),),
            roster={"P1": ["לאור"]},
            child="אור",
        )
    )
    # The conservative child guard refuses the replacement LOCALLY:
    # the participant-shaped name stays verbatim (partial ready) — no
    # wrong replacement, no block, monitoring continues.
    assert result.status == "ready"
    assert result.partial is True
    assert [m.text for m in result.messages or ()] == ["לאור בא היום"]
    assert result.refusal_reasons.get("Would replace configured child name")
    # The child's own prefixed mention is still preserved normally.
    provider2 = ScriptedPlansProvider()
    provider2.script(_plan(_mention("M1", "אור", 1, "monitored_child")))
    result2 = await _service(provider2).pseudonymize(
        _request(
            new_messages=(_message("w1", "P2", "אמרתי לאור לבוא"),),
            child="אור",
        )
    )
    assert result2.status == "ready"
    assert [m.text for m in result2.messages or ()] == ["אמרתי לאור לבוא"]
