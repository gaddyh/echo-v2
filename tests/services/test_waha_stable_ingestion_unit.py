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
    assert WahaStableIngestionSettings().max_attempts == 5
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


class _FakeEntities:
    """In-memory GuardExternalEntityRepository stand-in."""

    def __init__(self) -> None:
        self.states: dict[str, Any] = {}
        self.commits: list[Any] = []

    async def load_state(self, *, monitored_child_id: str, scope: str) -> Any:
        from echo_v2.services.guard_external_entity_registry import (
            empty_external_entity_state,
        )
        from echo_v2.services.guard_identity_registry import (
            key_verification_fingerprint,
        )

        return self.states.get(scope) or empty_external_entity_state(
            scope, key_fingerprint=key_verification_fingerprint(SECRET)
        )

    async def commit_staged(
        self, *, monitored_child_id: str, staging: Any, session: Any = None
    ) -> int:
        from echo_v2.services.guard_external_entity_registry import (
            GuardExternalEntityState,
        )

        self.commits.append(staging)
        self.states[staging.scope] = GuardExternalEntityState(
            scope=staging.scope,
            version=staging.base_version + 1,
            runtime_version=staging.runtime_version,
            alias_hashes=dict(staging.alias_hashes),
            next_entity_number=staging.next_entity_number,
            key_fingerprint=staging.key_fingerprint,
        )
        return staging.base_version + 1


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
    entities = _FakeEntities()
    transform = DerivedTextPseudonymizer(
        entities=entities,
        messages=InMemoryMessageRepository(),
        users=_FakeUsers(),
        pseudonymization=GuardPseudonymizationService(
            provider, model="unit-model", hmac_secret=SECRET
        ),
        hmac_secret=SECRET,
    )
    result = await transform(_derived_message(), "שלומי אמר שהוא בא")
    assert result == "E1 אמר שהוא בא"
    # The staged E state committed (the enrichment write is separate and
    # idempotent — a retry reproduces the same labels).
    assert len(entities.commits) == 1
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
        entities=_FakeEntities(),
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
        entities=_FakeEntities(),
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
