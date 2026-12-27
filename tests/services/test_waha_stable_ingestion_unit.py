"""Unit tests for the stable-pseudonymized WAHA ingestion primitives.

Covers the pure, non-database parts of Phase 2C: identifier-text
redaction (stable HMAC tokens, thresholds, single-pass), the opaque
pseudonymized chat id, settings parsing, and sanitized failure-code
hygiene. The database flow lives in
``tests/persistence/test_waha_stable_ingestion.py``.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from typing import Any

import pytest

from echo_v2.ports.whatsapp import MessageDirection
from echo_v2.services.guard_identity_registry import GuardUnifiedIdentityState
from echo_v2.services.waha_stable_ingestion import (
    GuardDerivedTextPseudonymizationError,
    WahaStableIngestionSettings,
    load_waha_stable_ingestion_settings,
    pseudonymized_chat_id,
    redact_text_identifiers,
)

SECRET = b"unit-test-secret-0123456789abcdef"
TOKEN = re.compile(r"#[0-9a-f]{8}")


def test_redact_phone_numbers_with_stable_tokens() -> None:
    text = "call me at 052-123-4567 today"
    redacted = redact_text_identifiers(text, SECRET)
    assert "052" not in redacted and "4567" not in redacted
    assert TOKEN.search(redacted)
    # The same number maps to the same token — context consistency.
    again = redact_text_identifiers("his number is 0521234567 ok", SECRET)
    assert redacted.split("#")[1][:8] == again.split("#")[1][:8]


def test_redact_jids_and_lids() -> None:
    text = (
        "from 972501234567@s.whatsapp.net and 1234567890:5@lid in 169776148148341@g.us"
    )
    redacted = redact_text_identifiers(text, SECRET)
    assert "@s.whatsapp.net" not in redacted
    assert "@lid" not in redacted
    assert "@g.us" not in redacted
    assert redacted.count("#") == 3


def test_redact_preserves_short_digit_runs() -> None:
    text = "100 shekels at 12:30 on 12.12.2026, room 7"
    assert redact_text_identifiers(text, SECRET) == text


def test_redact_is_single_pass_no_double_transformation() -> None:
    first = redact_text_identifiers("0521234567", SECRET)
    second = redact_text_identifiers(first, SECRET)
    assert first == second


def test_redact_is_secret_dependent() -> None:
    a = redact_text_identifiers("0521234567", SECRET)
    b = redact_text_identifiers("0521234567", b"other-secret-0123456789abcdef")
    assert a != b


def test_redact_wa_me_link_carries_the_phone() -> None:
    redacted = redact_text_identifiers("https://wa.me/972501234567", SECRET)
    assert "972501234567" not in redacted


def test_pseudonymized_chat_id_shape_and_validation() -> None:
    scope = "a" * 64
    chat_id = pseudonymized_chat_id(scope, "g.us")
    assert chat_id == f"{scope}@g.us"
    with pytest.raises(ValueError):
        pseudonymized_chat_id("", "g.us")
    with pytest.raises(ValueError):
        pseudonymized_chat_id("bad@scope", "g.us")
    with pytest.raises(ValueError):
        pseudonymized_chat_id(scope, "")
    with pytest.raises(ValueError):
        pseudonymized_chat_id(scope, "no-dot-suffix")


def test_settings_defaults_and_env_parsing() -> None:
    # The 3-attempt budget is the owner decision of 2026-12-24 (all
    # replay retry recoveries occurred within two attempts; the
    # fallback-to-analysis worst case halves to ~13.7 minutes).
    assert WahaStableIngestionSettings().max_attempts == 3
    settings = load_waha_stable_ingestion_settings(
        {
            "WAHA_STABLE_PSEUDONYMIZATION_MAX_ATTEMPTS": "3",
            "WAHA_STABLE_PSEUDONYMIZATION_BACKOFF_SECONDS": "120",
            "WAHA_STABLE_PSEUDONYMIZATION_STALE_RETRIES": "1",
        }
    )
    assert settings == WahaStableIngestionSettings(3, 120, 1)
    with pytest.raises(ValueError, match="expected an integer"):
        load_waha_stable_ingestion_settings(
            {"WAHA_STABLE_PSEUDONYMIZATION_MAX_ATTEMPTS": "x"}
        )
    with pytest.raises(ValueError, match="positive"):
        load_waha_stable_ingestion_settings(
            {"WAHA_STABLE_PSEUDONYMIZATION_STALE_RETRIES": "-1"}
        )


def test_derived_text_error_is_sanitized() -> None:
    exc = GuardDerivedTextPseudonymizationError("registry_conflict")
    assert "registry_conflict" in str(exc)


# --- DerivedTextPseudonymizer (media-derived-text boundary) -------------------


class _FakeIdentityRegistry:
    """In-memory GuardParticipantIdentityRegistry stand-in (unified)."""

    def __init__(self) -> None:
        self.states: dict[str, GuardUnifiedIdentityState] = {}
        self.commits: list[Any] = []

    async def load_unified_state_by_scope(
        self, monitored_child_id: str, scope_hash: str
    ) -> GuardUnifiedIdentityState:
        from guardmyteen_ai.identity_pseudonymizer import VERSION

        return self.states.get(scope_hash) or GuardUnifiedIdentityState(
            scope=scope_hash,
            sender_keys={},
            name_keys={},
            next_label=1,
            runtime_version=str(VERSION),
            key_fingerprint=_key_fingerprint(),
        )

    def staged_identity_state(self, state: Any, staged_entities: Any) -> Any:
        from dataclasses import replace as _replace

        self._last_state = state
        self._last_entities = dict(staged_entities)
        return _replace(state, name_keys=dict(staged_entities))

    async def commit_staged_by_scope(
        self,
        monitored_child_id: str,
        scope_hash: str,
        staging: Any,
        *,
        session: Any = None,
    ) -> int:
        from guardmyteen_ai.identity_pseudonymizer import VERSION

        self.commits.append(staging)
        self.states[scope_hash] = GuardUnifiedIdentityState(
            scope=scope_hash,
            sender_keys={},
            name_keys=dict(staging.name_keys),
            next_label=max(
                (int(label[1:]) for label in staging.name_keys.values()), default=0
            )
            + 1,
            runtime_version=str(VERSION),
            key_fingerprint=_key_fingerprint(),
        )
        return len(staging.name_keys)


def _key_fingerprint() -> str:
    from echo_v2.services.guard_identity_registry import (
        key_verification_fingerprint,
    )

    return key_verification_fingerprint(SECRET)


class _FakeUsers:
    async def get_user_info_by_id(self, user_id: str) -> tuple[str, str | None]:
        return ("+972500000000", "מיקה")


class _PlansProvider:
    def __init__(self, plans: dict[tuple[str, str], list[dict[str, Any]]]) -> None:
        self.plans = plans
        self.payloads: list[dict[str, Any]] = []

    async def complete_structured(
        self, *, prompt: str, data: str, decision_type: object, schema_name: str
    ) -> Any:
        from guardmyteen_ai.identity_pseudonymizer import (
            IdentityMention,
            IdentityPlan,
        )

        self.payloads.append(json.loads(data))
        mentions = []
        for message in self.payloads[-1]["conversation"]["latest_messages"]:
            for row in self.plans[(message["sender"], message["text"])]:
                mentions.append(IdentityMention(message_id=message["id"], **dict(row)))
        return type(
            "C",
            (),
            {
                "decision": IdentityPlan(mentions=mentions),
                "model": "unit-model",
                "input_tokens": 3,
                "output_tokens": 2,
                "cached_input_tokens": 1,
                "cache_write_tokens": 0,
            },
        )()


def _derived_message(**overrides: Any) -> Any:
    from echo_v2.domain.chat import Message

    defaults = {
        "id": "m1",
        "user_id": "child-1",
        "connection_id": "conn-1",
        "chat_id": "a" * 64 + "@g.us",
        "provider_message_id": "wD1",
        "direction": MessageDirection.INBOUND,
        "sender_id": "P3",
        "sender_name": "P3",
        "timestamp": datetime(2026, 12, 20, 9, 0, tzinfo=timezone.utc),
        "message_type": "audio",
    }
    defaults.update(overrides)
    return Message(**defaults)


async def test_derived_text_pseudonymizer_happy_path() -> None:
    from echo_v2.persistence.chat_repositories import InMemoryMessageRepository
    from echo_v2.services.guard_pseudonymization import (
        GuardPseudonymizationService,
    )
    from echo_v2.services.waha_stable_ingestion import DerivedTextPseudonymizer

    provider = _PlansProvider(
        {
            ("P3", "שלומי אמר שהוא בא"): [
                {
                    "surface": "שלומי",
                    "occurrence": 1,
                    "role": "other_person",
                    "entity_id": "E1",
                    "evidence_message_id": None,
                }
            ]
        }
    )
    class Recorder:
        def __init__(self) -> None:
            self.rows: list[Any] = []

        async def record(self, context: Any, payload: Any) -> None:
            self.rows.append((context, payload))

    registry = _FakeIdentityRegistry()
    recorder = Recorder()
    transform = DerivedTextPseudonymizer(
        identity_registry=registry,
        messages=InMemoryMessageRepository(),
        users=_FakeUsers(),
        pseudonymization=GuardPseudonymizationService(
            provider, model="unit-model", hmac_secret=SECRET
        ),
        hmac_secret=SECRET,
        ai_usage=recorder,
    )
    result = await transform(_derived_message(), "שלומי אמר שהוא בא")
    assert len(recorder.rows) == 1
    usage_context, usage = recorder.rows[0]
    assert usage_context.operation == "guard_pseudonymization"
    assert usage.cached_tokens == 1
    assert usage.usage_details["cache_write_tokens"] == 0
    assert usage.usage_details["calls"] == 1
    assert usage.usage_details["derived_text"] is True
    assert result == "P1 אמר שהוא בא"
    # The staged E state committed (the enrichment write is separate and
    # idempotent — a retry reproduces the same labels).
    assert len(registry.commits) == 1
    # The model input carried the P-label sender, the opaque scope and
    # NO raw identifiers.
    payload = provider.payloads[0]
    assert payload["conversation"]["latest_messages"][0]["sender"] == "P3"
    assert payload["conversation"]["context"]["chat_type"] == "group"
    assert "child-1" not in json.dumps(payload)


async def test_derived_text_pseudonymizer_refusal_raises_sanitized() -> None:
    from echo_v2.persistence.chat_repositories import InMemoryMessageRepository
    from echo_v2.services.guard_pseudonymization import GuardPseudonymizationService
    from echo_v2.services.waha_stable_ingestion import DerivedTextPseudonymizer

    # An empty plan leaves the sender's own roster-classified name
    # unmentioned — with an empty roster this instead produces no gaps;
    # force the refusal through a failing provider (unresolved path).
    class _Failing:
        async def complete_structured(self, **kwargs: Any) -> Any:
            raise RuntimeError("provider down")

    transform = DerivedTextPseudonymizer(
        identity_registry=_FakeIdentityRegistry(),
        messages=InMemoryMessageRepository(),
        users=_FakeUsers(),
        pseudonymization=GuardPseudonymizationService(
            _Failing(), model="unit-model", hmac_secret=SECRET
        ),
        hmac_secret=SECRET,
    )
    with pytest.raises(GuardDerivedTextPseudonymizationError, match="provider_error"):
        await transform(_derived_message(), "שלומי אמר שהוא בא")


async def test_derived_text_pseudonymizer_rejects_non_stable_sender() -> None:
    from echo_v2.persistence.chat_repositories import InMemoryMessageRepository
    from echo_v2.services.guard_pseudonymization import GuardPseudonymizationService
    from echo_v2.services.waha_stable_ingestion import DerivedTextPseudonymizer

    transform = DerivedTextPseudonymizer(
        identity_registry=_FakeIdentityRegistry(),
        messages=InMemoryMessageRepository(),
        users=_FakeUsers(),
        pseudonymization=GuardPseudonymizationService(
            _PlansProvider({}), model="unit-model", hmac_secret=SECRET
        ),
        hmac_secret=SECRET,
    )
    with pytest.raises(
        GuardDerivedTextPseudonymizationError, match="sender_identity_invalid"
    ):
        await transform(
            _derived_message(sender_name="raw display name", sender_id="raw"),
            "text",
        )


# --- review fix 3: complete technical identifier redaction -------------------


def test_redact_short_lid_and_group_identifiers_regardless_of_digits() -> None:
    # Short LIDs survive the old ≥9 phone threshold — the server suffix
    # proves these are identifiers and they are ALWAYS redacted.
    for text in ("123456@lid", "12@g.us", "1@newsletter", "7@c.us"):
        redacted = redact_text_identifiers(f"x {text} y", SECRET)
        assert text not in redacted, text


def test_redact_device_suffix_jids() -> None:
    redacted = redact_text_identifiers(
        "call 123:0@lid or 972501234567:70@s.whatsapp.net", SECRET
    )
    assert "@lid" not in redacted and "@s.whatsapp.net" not in redacted


def test_redact_phone_number_formats() -> None:
    for text in ("052-123-4567", "972501234567", "+972 50 123 4567", "(050) 1234567"):
        redacted = redact_text_identifiers(f"call {text} now", SECRET)
        assert "123" not in redacted.replace("#", ""), text


def test_redact_preserves_ordinary_numeric_text() -> None:
    text = "100 שקלים בשעה 12:30 בתאריך 12.12.2026 חדר 7 קומה 3"
    assert redact_text_identifiers(text, SECRET) == text


def test_redact_mixed_jid_and_ordinary_numbers() -> None:
    redacted = redact_text_identifiers(
        "בבניין 12 בשעה 10 נפגשים אבל 12345678@lid לא", SECRET
    )
    assert "12" in redacted and "10" in redacted
    assert "@lid" not in redacted


# --- review fix 2: media-derived historical identity resolution --------------


async def test_derived_text_resolves_historical_candidates() -> None:
    """A derived text mentioning a name with a HISTORICAL association
    resolves through the unified registry: a unique association reuses
    that P; several associations become the alternative token."""
    from echo_v2.persistence.chat_repositories import InMemoryMessageRepository
    from echo_v2.services.guard_pseudonymization import GuardPseudonymizationService
    from echo_v2.services.waha_stable_ingestion import DerivedTextPseudonymizer

    provider = _PlansProvider(
        {
            ("P3", "שלומי כעס"): [
                {
                    "surface": "שלומי",
                    "occurrence": 1,
                    "role": "other_person",
                    "entity_id": "E1",
                    "evidence_message_id": None,
                }
            ]
        }
    )
    registry = _FakeIdentityRegistry()
    transform = DerivedTextPseudonymizer(
        identity_registry=registry,
        messages=InMemoryMessageRepository(),
        users=_FakeUsers(),
        pseudonymization=GuardPseudonymizationService(
            provider, model="unit-model", hmac_secret=SECRET
        ),
        hmac_secret=SECRET,
    )
    # Seed a historical alias association: שלומי → P1 (an inactive
    # participant) in the scope of the message's chat id.
    from echo_v2.services.guard_identity_registry import GuardUnifiedIdentityState

    message = _derived_message()
    scope = message.chat_id.partition("@")[0]
    from guardmyteen_ai.identity_pseudonymizer import VERSION

    from echo_v2.services.guard_identity_registry import runtime_alias_hash

    state = GuardUnifiedIdentityState(
        scope=scope,
        name_keys={runtime_alias_hash(SECRET, scope, "שלומי"): "P1"},
        next_label=2,
        runtime_version=str(VERSION),
    )
    registry.states[scope] = state
    result = await transform(message, "שלומי כעס")
    assert result == "P1 כעס"


async def test_derived_text_historical_collision_becomes_alternatives() -> None:
    from echo_v2.persistence.chat_repositories import InMemoryMessageRepository
    from echo_v2.services.guard_pseudonymization import GuardPseudonymizationService
    from echo_v2.services.waha_stable_ingestion import DerivedTextPseudonymizer

    provider = _PlansProvider(
        {
            ("P3", "דנה אמרה"): [
                {
                    "surface": "דנה",
                    "occurrence": 1,
                    "role": "ambiguous",
                    "entity_id": None,
                    "evidence_message_id": None,
                }
            ]
        }
    )
    registry = _FakeIdentityRegistry()
    transform = DerivedTextPseudonymizer(
        identity_registry=registry,
        messages=InMemoryMessageRepository(),
        users=_FakeUsers(),
        pseudonymization=GuardPseudonymizationService(
            provider, model="unit-model", hmac_secret=SECRET
        ),
        hmac_secret=SECRET,
    )
    message = _derived_message()
    scope = message.chat_id.partition("@")[0]
    from guardmyteen_ai.identity_pseudonymizer import VERSION

    from echo_v2.services.guard_identity_registry import (
        GuardUnifiedIdentityState,
        runtime_alias_hash,
    )

    name_hash = runtime_alias_hash(SECRET, scope, "דנה")
    registry.states[scope] = GuardUnifiedIdentityState(
        scope=scope,
        collision_keys={name_hash: ["P1", "P4"]},
        next_label=5,
        runtime_version=str(VERSION),
    )
    result = await transform(message, "דנה אמרה")
    assert result == "P1/P4 אמרה"


async def test_derived_text_concurrent_allocation_retries_then_raises() -> None:
    """The derived-text boundary retries a concurrent-allocation
    refusal (reloading the state) and exhausts into the sanitized
    registry_stale_exhausted error."""
    from echo_v2.persistence.chat_repositories import InMemoryMessageRepository
    from echo_v2.services.guard_pseudonymization import GuardPseudonymizationService
    from echo_v2.services.waha_stable_ingestion import DerivedTextPseudonymizer

    provider = _PlansProvider({("P3", "text"): []})

    class _AlwaysRacing:
        calls = 0

        async def load_unified_state_by_scope(
            self, monitored_child_id: str, scope_hash: str
        ) -> Any:
            from guardmyteen_ai.identity_pseudonymizer import VERSION

            return GuardUnifiedIdentityState(
                scope=scope_hash, runtime_version=str(VERSION)
            )

        def staged_identity_state(self, state: Any, entities: Any) -> Any:
            return state

        async def commit_staged_by_scope(
            self,
            monitored_child_id: str,
            scope_hash: str,
            staging: Any,
            *,
            session: Any = None,
        ) -> int:
            from echo_v2.services.guard_identity_registry import (
                GuardIdentityConcurrentAllocationError,
            )

            _AlwaysRacing.calls += 1
            raise GuardIdentityConcurrentAllocationError("race")

    transform = DerivedTextPseudonymizer(
        identity_registry=_AlwaysRacing(),
        messages=InMemoryMessageRepository(),
        users=_FakeUsers(),
        pseudonymization=GuardPseudonymizationService(
            provider, model="unit-model", hmac_secret=SECRET
        ),
        hmac_secret=SECRET,
        settings=__import__(
            "echo_v2.services.waha_stable_ingestion", fromlist=["x"]
        ).WahaStableIngestionSettings(stale_retries=1),
    )
    with pytest.raises(
        GuardDerivedTextPseudonymizationError, match="registry_stale_exhausted"
    ):
        await transform(_derived_message(), "text")
    assert _AlwaysRacing.calls == 2


async def test_derived_text_registry_conflict_raises_sanitized() -> None:
    from echo_v2.persistence.chat_repositories import InMemoryMessageRepository
    from echo_v2.services.guard_pseudonymization import GuardPseudonymizationService
    from echo_v2.services.waha_stable_ingestion import DerivedTextPseudonymizer

    provider = _PlansProvider({("P3", "text"): []})

    class _ConflictRegistry(_FakeIdentityRegistry):
        async def commit_staged_by_scope(
            self,
            monitored_child_id: str,
            scope_hash: str,
            staging: Any,
            *,
            session: Any = None,
        ) -> int:
            from echo_v2.services.guard_identity_registry import (
                GuardIdentityResolutionError,
            )

            raise GuardIdentityResolutionError("append-only violation")

    transform = DerivedTextPseudonymizer(
        identity_registry=_ConflictRegistry(),
        messages=InMemoryMessageRepository(),
        users=_FakeUsers(),
        pseudonymization=GuardPseudonymizationService(
            provider, model="unit-model", hmac_secret=SECRET
        ),
        hmac_secret=SECRET,
    )
    with pytest.raises(
        GuardDerivedTextPseudonymizationError, match="registry_conflict"
    ):
        await transform(_derived_message(), "text")


async def test_derived_text_pseudonymizer_newsletter_exempt() -> None:
    """The newsletter exemption: derived text from @newsletter channel
    posts (audio transcripts, image/video descriptions, document
    summaries, link inspections) is published channel content — it
    NEVER enters the pseudonymization boundary. The text is returned
    verbatim with zero model calls and zero registry access."""
    from echo_v2.persistence.chat_repositories import InMemoryMessageRepository
    from echo_v2.services.guard_pseudonymization import (
        GuardPseudonymizationService,
    )
    from echo_v2.services.waha_stable_ingestion import DerivedTextPseudonymizer

    class _ExplodingProvider(_PlansProvider):
        def __init__(self) -> None:
            super().__init__({})
            self.calls = 0

        async def complete_structured(self, **kwargs: Any) -> Any:
            self.calls += 1
            raise AssertionError("the model must never be called for a newsletter")

    provider = _ExplodingProvider()
    registry = _FakeIdentityRegistry()
    transform = DerivedTextPseudonymizer(
        identity_registry=registry,
        messages=InMemoryMessageRepository(),
        users=_FakeUsers(),
        pseudonymization=GuardPseudonymizationService(
            provider, model="unit-model", hmac_secret=SECRET
        ),
        hmac_secret=SECRET,
    )
    message = _derived_message(
        chat_id="123456789@newsletter",
        sender_id=None,
        sender_name="ערוץ החדשות",
    )
    text = "שלומי ודנה מדווחים על העדכון"
    result = await transform(message, text)
    assert result == text
    assert provider.calls == 0
    assert registry.commits == []


async def test_derived_text_fallback_redacts_identifiers_only() -> None:
    """The deterministic-identifier-only fallback for media-derived text
    (Phase 2E policy point 5): technical identifiers redacted with the
    same HMAC tokens, personal names verbatim, zero model calls."""
    from echo_v2.persistence.chat_repositories import InMemoryMessageRepository
    from echo_v2.services.guard_pseudonymization import GuardPseudonymizationService
    from echo_v2.services.waha_stable_ingestion import (
        DerivedTextPseudonymizer,
        redact_text_identifiers,
    )

    class _Unused:
        async def complete_structured(self, **kwargs: Any) -> Any:  # pragma: no cover
            raise AssertionError("the fallback must not call the model")

    transform = DerivedTextPseudonymizer(
        identity_registry=_FakeIdentityRegistry(),
        messages=InMemoryMessageRepository(),
        users=_FakeUsers(),
        pseudonymization=GuardPseudonymizationService(
            _Unused(), model="unit-model", hmac_secret=SECRET
        ),
        hmac_secret=SECRET,
    )
    text = "שלומי אמר להתקשר ל־972501234567 או בקבוצה 123456789012345@g.us"
    out = transform.fallback_text(text)
    assert out == redact_text_identifiers(text, SECRET)
    assert "972501234567" not in out
    assert "@g.us" not in out
    assert "שלומי" in out


def test_redact_legacy_group_jid_as_one_opaque_token() -> None:
    """Legacy group ids (``<creator-phone>-<creation-timestamp>@g.us``,
    groups created before WhatsApp's ~Nov-2021 format change) are ONE
    opaque identifier: the whole JID redacts to a single token — no
    creator digits, no hyphen, no server suffix survives. The JID pass
    must catch the composite BEFORE the phone pass, so short components
    (below the phone-digit threshold) can never leak the creator part
    (regression: ``12345-678@g.us`` used to leave ``12345-``)."""
    long_form = "join 972508765432-1580000000@g.us please"
    redacted = redact_text_identifiers(long_form, SECRET)
    assert redacted == "join #ff84790c please"
    assert "972508765432" not in redacted
    assert "1580000000" not in redacted
    assert "@g.us" not in redacted
    assert "-" not in redacted, "one token, never a split redaction"


def test_redact_legacy_group_jid_short_components() -> None:
    """Short numeric components (a short creator phone and/or a short
    timestamp) stay fully redacted — the server suffix proves the run
    is an identifier, so the phone-digit threshold never applies."""
    redacted = redact_text_identifiers("short 12345-678@g.us now", SECRET)
    assert redacted == "short #5d433932 now"
    assert "12345" not in redacted
    assert "678" not in redacted


def test_redact_legacy_group_jid_deterministic_and_distinct() -> None:
    """The same legacy JID maps to the same token forever (context
    consistency); distinct JIDs map to distinct tokens."""
    twice = redact_text_identifiers(
        "972508765432-1580000000@g.us twice 972508765432-1580000000@g.us",
        SECRET,
    )
    tokens = twice.split()
    assert tokens[0] == tokens[2], "the same JID maps to the same token"
    other = redact_text_identifiers("972508765433-1580000000@g.us", SECRET)
    assert other != twice.split()[0], "distinct JIDs map to distinct tokens"


def test_redact_existing_jid_formats_unchanged_by_legacy_support() -> None:
    """Extending the JID shape for legacy group ids must not change the
    redaction of every pre-existing format (same tokens as before)."""
    assert (
        redact_text_identifiers("plain 169776148148341@g.us ok", SECRET)
        == "plain #51b0c64a ok"
    )
    assert (
        redact_text_identifiers("person 972501234567@s.whatsapp.net x", SECRET)
        == "person #5aadefd5 x"
    )
    assert (
        redact_text_identifiers("lid 1234567890:5@lid y", SECRET) == "lid #9b12bc91 y"
    )
    assert (
        redact_text_identifiers("channel 120363402083931628@newsletter z", SECRET)
        == "channel #dcf37748 z"
    )


def test_redact_legacy_group_jid_structure_preserved_no_collision() -> None:
    """The composite user part keeps its STRUCTURE in the hashed input:
    ``12345-678`` and ``123456-78`` contain the same digits but are
    DIFFERENT groups and must never share a token (regression: the
    digit-stripping hash mapped both to one token)."""
    a = redact_text_identifiers("12345-678@g.us", SECRET)
    b = redact_text_identifiers("123456-78@g.us", SECRET)
    assert a != b
    assert TOKEN.fullmatch(a) and TOKEN.fullmatch(b)
    # the token is over the structured user part, so it also differs
    # from the token of the digits-only form of the same run
    c = redact_text_identifiers("12345678@g.us", SECRET)
    assert a != c and b != c


def test_redact_bot_jids_in_text() -> None:
    """A bot JID inside message text is a third-party identifier exactly
    like a phone JID or LID — always redacted, no digit floor."""
    redacted = redact_text_identifiers("ask 867051314767696@bot later", SECRET)
    assert "@bot" not in redacted
    assert "867051314767696" not in redacted
    assert TOKEN.search(redacted)


def test_pseudonymized_bot_chat_id_preserves_namespace() -> None:
    """The opaque stable-mode chat id for an @bot chat keeps the bot
    server suffix verbatim (never @c.us), so every suffix-based branch
    keeps working; the suffix is also validated against the server set."""
    scope = "b" * 64
    chat_id = pseudonymized_chat_id(scope, "bot")
    assert chat_id == f"{scope}@bot"
    with pytest.raises(ValueError):
        pseudonymized_chat_id(scope, "bots")



def test_wfm_exempt_user_ids_are_explicit_uuids() -> None:
    key = "WFM_PSEUDONYMIZATION_EXEMPT_USER_IDS"
    user_id = "12345678-1234-5678-9abc-123456789abc"
    assert not load_waha_stable_ingestion_settings({}).wfm_exempt_user_ids
    settings = load_waha_stable_ingestion_settings({key: user_id})
    assert settings.wfm_exempt_user_ids == frozenset({user_id})
    with pytest.raises(ValueError, match=key):
        load_waha_stable_ingestion_settings({key: "not-a-user-id"})


async def test_wfm_derived_text_keeps_names_without_model() -> None:
    from echo_v2.persistence.chat_repositories import InMemoryMessageRepository
    from echo_v2.services.guard_pseudonymization import GuardPseudonymizationService
    from echo_v2.services.waha_stable_ingestion import DerivedTextPseudonymizer

    registry = _FakeIdentityRegistry()
    provider = _PlansProvider({})
    transform = DerivedTextPseudonymizer(
        identity_registry=registry,
        messages=InMemoryMessageRepository(),
        users=_FakeUsers(),
        pseudonymization=GuardPseudonymizationService(
            provider, model="unit-model", hmac_secret=SECRET
        ),
        hmac_secret=SECRET,
        settings=WahaStableIngestionSettings(
            wfm_exempt_user_ids=frozenset({"child-1"})
        ),
    )
    message = _derived_message(chat_id="123456789@g.us", sender_name="Dana")
    assert await transform(message, "Dana is coming") == "Dana is coming"
    assert registry.commits == []
