"""Unit tests for the Baileys stable-pseudonymization orchestrator.

Covers the failure classification, sanitized-error paths, chunk-edge
cases and observability of ``BaileysStableIngestionService`` with
fakes — the database flow (claim/ledger, registries, sanitized
messages) lives in
``tests/persistence/test_baileys_stable_ingestion.py``.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import pytest

from echo_v2.persistence.chat_repositories import (
    InMemoryChatStateRepository,
    InMemoryIngestionRepository,
    InMemoryMessageRepository,
)
from echo_v2.ports.whatsapp import (
    ConnectionRef,
    MessageDirection,
    MessageKind,
    ProviderMessageEvent,
)
from echo_v2.services.baileys_stable_ingestion import (
    BaileysStableIngestionService,
    BaileysStableItem,
)
from echo_v2.services.chat_ingestion import ChatIngestionService
from echo_v2.services.guard_identity_registry import (
    GuardIdentityConcurrentAllocationError,
    GuardIdentityExhaustionError,
    GuardIdentityResolutionError,
    GuardIdentitySecretMismatchError,
    GuardIdentityVerificationMissingError,
    GuardUnifiedIdentityState,
    GuardUnifiedSenderResolution,
)
from echo_v2.services.guard_pseudonymization import (
    GuardPseudonymizationMessage,
    GuardPseudonymizationResult,
)
from echo_v2.services.waha_stable_ingestion import WahaStableIngestionSettings

SECRET = b"unit-test-secret-0123456789abcdef"
CHAT = "169776148148341@g.us"
S1 = "972501111111@s.whatsapp.net"
PUSH = "שלומי"
DAY1 = datetime(2026, 12, 20, 9, 0, tzinfo=timezone.utc)


class _Envelope:
    def __init__(self, event_id: str) -> None:
        self.event_id = event_id


class _Claim:
    def __init__(self, event_id: str) -> None:
        self.event = _Envelope(event_id)
        self.worker_id = "unit-worker"


def _item(
    message_id: str = "m1",
    *,
    chat_id: str = CHAT,
    text: str | None = "היי",
    direction: MessageDirection = MessageDirection.INBOUND,
    sender_id: str | None = S1,
    kind: MessageKind = MessageKind.TEXT,
) -> BaileysStableItem:
    event = ProviderMessageEvent(
        event_id=f"message:conn:{message_id}",
        connection=ConnectionRef("baileys", "conn"),
        chat_id=chat_id,
        provider_message_id=message_id,
        direction=direction,
        source=None,
        timestamp=DAY1,
        kind=kind,
        text=text,
        sender_id=sender_id,
        sender_name=PUSH if sender_id is not None else None,
        is_group=chat_id.endswith("@g.us"),
    )
    return BaileysStableItem(
        claimed=_Claim(f"e-{message_id}"),  # type: ignore[arg-type]
        event=event,
        user_id="child-1",
        connection_id="conn-db-1",
    )


class _Registry:
    """Configurable GuardParticipantIdentityRegistry stand-in."""

    def __init__(
        self,
        *,
        raise_on_allocate: Exception | None = None,
        stale_commits: int = 0,
        labels: dict[str, str] | None = None,
    ) -> None:
        self.raise_on_allocate = raise_on_allocate
        self.stale_commits = stale_commits
        self.labels = labels or {S1: "P1"}
        self.commits: list[Any] = []

    async def resolve_or_allocate_senders(self, child_id: str, chat_id: str, senders):
        if self.raise_on_allocate is not None:
            raise self.raise_on_allocate
        return GuardUnifiedSenderResolution(labels=dict(self.labels))

    async def load_unified_state(self, child_id: str, chat_id: str):
        return GuardUnifiedIdentityState(
            scope="a" * 64,
            sender_keys={},
            name_keys={},
            next_label=2,
            runtime_version="unit",
            key_fingerprint="f" * 64,
        )

    def staged_identity_state(self, state: Any, staged_entities: Any) -> Any:
        return ("staging", dict(staged_entities))

    async def commit_staged(
        self, child_id: str, chat_id: str, staging: Any, **kw: Any
    ) -> int:
        if self.stale_commits > 0:
            self.stale_commits -= 1
            raise GuardIdentityConcurrentAllocationError("stale")
        self.commits.append(staging)
        return 0


class _Pseudonymization:
    """Configurable GuardPseudonymizationService stand-in."""

    model = "unit-model"

    def __init__(self, results: list[GuardPseudonymizationResult]) -> None:
        self.results = list(results)
        self.requests: list[Any] = []

    async def pseudonymize(self, request: Any) -> GuardPseudonymizationResult:
        self.requests.append(request)
        return self.results.pop(0)


def _ready_result(
    *texts: str, message_ids: tuple[str, ...] = ("m1",)
) -> GuardPseudonymizationResult:
    return GuardPseudonymizationResult(
        status="ready",
        service_version="unit",
        messages=tuple(
            GuardPseudonymizationMessage(message_id=message_id, sender="P1", text=text)
            for message_id, text in zip(message_ids, texts, strict=True)
        ),
        staged_entities={},
        calls=1,
        input_tokens=3,
        output_tokens=2,
        cached_input_tokens=1,
        cache_write_tokens=0,
        latency_ms=5.0,
    )


class _Users:
    async def get_user_info_by_id(self, user_id: str) -> tuple[str, str | None]:
        return ("+972500000000", "מיקה")


class _Recorder:
    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.rows: list[Any] = []

    async def record(self, context: Any, payload: Any) -> None:
        if self.fail:
            raise RuntimeError("ledger down")
        self.rows.append((context, payload))


class _RaisingIngestion(ChatIngestionService):
    async def ingest_message(self, event, *, user_id: str, connection_id: str) -> bool:
        raise RuntimeError("db down")


def _service(
    *,
    registry: _Registry | None = None,
    pseudonymization: _Pseudonymization | None = None,
    ingestion: ChatIngestionService | None = None,
    ai_usage: Any | None = None,
    settings: WahaStableIngestionSettings | None = None,
    excluded: frozenset[str] = frozenset(),
) -> tuple[BaileysStableIngestionService, InMemoryMessageRepository]:
    messages = InMemoryMessageRepository()
    stable = BaileysStableIngestionService(
        messages=messages,
        ingestion=ingestion
        or ChatIngestionService(
            InMemoryIngestionRepository(messages, InMemoryChatStateRepository()),
            private_only=False,
        ),
        users=_Users(),
        identity_registry=registry or _Registry(),  # type: ignore[arg-type]
        pseudonymization=pseudonymization
        or _Pseudonymization([_ready_result("P1 היי")]),  # type: ignore[arg-type]
        hmac_secret=SECRET,
        excluded_chat_ids=excluded,
        settings=settings,
        ai_usage=ai_usage,
    )
    return stable, messages


async def test_invalid_chat_identity_fails_sanitized() -> None:
    stable, _ = _service()
    result = await stable.process_batch([_item(chat_id="not-a-jid")])
    assert [code for _, code in result.failed] == ["chat_identity_invalid"]
    assert not result.completed


async def test_newsletter_ingest_failure_returns_sanitized_code() -> None:
    stable, _ = _service(ingestion=_RaisingIngestion(_unused := None))  # type: ignore[arg-type]
    result = await stable.process_batch(
        [_item(chat_id="123456789@newsletter", sender_id=None)]
    )
    assert [code for _, code in result.failed] == ["error_RuntimeError"]


async def test_media_only_passthrough_needs_no_model_call() -> None:
    pseudonymization = _Pseudonymization([_ready_result("P1 היי")])
    stable, messages = _service(pseudonymization=pseudonymization)
    item = _item(text=None, kind=MessageKind.AUDIO)
    result = await stable.process_batch([item])
    assert result.completed == (item,)
    assert not result.failed
    assert pseudonymization.requests == []
    stored = await messages.list_recent_for_chat(
        user_id="child-1", chat_id=_stored_chat(messages)
    )
    assert len(stored) == 1
    assert stored[0].sender_name == "P1"
    assert stored[0].text is None


def _stored_chat(messages: InMemoryMessageRepository) -> str:
    chats = {m.chat_id for m in messages._messages.values()}
    assert len(chats) == 1
    return next(iter(chats))


async def test_media_only_passthrough_ingest_failure_sanitized() -> None:
    stable, _ = _service(ingestion=_RaisingIngestion(None))  # type: ignore[arg-type]
    result = await stable.process_batch([_item(text=None, kind=MessageKind.AUDIO)])
    assert [code for _, code in result.failed] == ["error_RuntimeError"]


async def test_mixed_batch_commits_passthrough_with_first_chunk() -> None:
    """A text message and a media-only message of the same chat: the
    media-only event has no model work and is routed right after the
    first successful chunk's name-key commit."""
    stable, messages = _service()
    text_item = _item(message_id="m1")
    media_item = _item(message_id="m2", text=None, kind=MessageKind.AUDIO)
    result = await stable.process_batch([text_item, media_item])
    assert result.completed == (text_item, media_item)
    assert not result.failed
    stored = await messages.list_recent_for_chat(
        user_id="child-1", chat_id=_stored_chat(messages)
    )
    assert {row.provider_message_id for row in stored} == {"m1", "m2"}
    by_id = {row.provider_message_id: row for row in stored}
    assert by_id["m1"].text == "P1 היי"
    assert by_id["m2"].text is None
    assert by_id["m2"].sender_name == "P1"


async def test_sanitized_ingest_failure_returns_sanitized_code() -> None:
    stable, _ = _service(ingestion=_RaisingIngestion(_unused := None))  # type: ignore[arg-type]
    result = await stable.process_batch([_item()])
    assert [code for _, code in result.failed] == ["error_RuntimeError"]


async def test_review_required_holds_with_sanitized_code() -> None:
    pseudonymization = _Pseudonymization(
        [
            GuardPseudonymizationResult(
                status="review_required",
                service_version="unit",
                failure_code="coverage_gap",
            )
        ]
    )
    stable, _ = _service(pseudonymization=pseudonymization)
    result = await stable.process_batch([_item()])
    assert [code for _, code in result.failed] == ["coverage_gap"]
    assert result.review_required == 1
    assert result.model_calls == 0


async def test_output_contract_violation_holds() -> None:
    # `ready` but the result maps no message onto the request's single
    # message — an output-contract violation, never a partial commit.
    pseudonymization = _Pseudonymization(
        [_ready_result("P1 היי", message_ids=("other-message",))]
    )
    stable, _ = _service(pseudonymization=pseudonymization)
    result = await stable.process_batch([_item()])
    assert [code for _, code in result.failed] == ["output_contract_violation"]


async def test_registry_stale_exhausted_holds() -> None:
    registry = _Registry(stale_commits=99)
    stable, _ = _service(
        registry=registry, settings=WahaStableIngestionSettings(5, 60, 0)
    )
    result = await stable.process_batch([_item()])
    assert [code for _, code in result.failed] == ["registry_stale_exhausted"]
    assert result.stale_retries == 1


@pytest.mark.parametrize(
    ("error", "code"),
    [
        (GuardIdentityExhaustionError("x"), "identity_exhausted"),
        (GuardIdentitySecretMismatchError("x"), "identity_key_mismatch"),
        (GuardIdentityVerificationMissingError("x"), "identity_key_mismatch"),
        (GuardIdentityResolutionError("x"), "registry_conflict"),
        (RuntimeError("x"), "error_RuntimeError"),
    ],
)
async def test_group_exception_classification(error: Exception, code: str) -> None:
    stable, _ = _service(registry=_Registry(raise_on_allocate=error))
    result = await stable.process_batch([_item()])
    assert [failure_code for _, failure_code in result.failed] == [code]
    assert not result.completed


async def test_ai_usage_ledger_recorded_and_best_effort() -> None:
    recorder = _Recorder()
    stable, _ = _service(ai_usage=recorder)
    result = await stable.process_batch([_item()])
    assert result.completed
    assert result.model_calls == 1
    assert len(recorder.rows) == 1
    context, payload = recorder.rows[0]
    assert context.operation == "guard_pseudonymization"
    assert payload.usage_details["pseudonymization_status"] == "ready"
    assert payload.cached_tokens == 1
    assert payload.usage_details["cache_write_tokens"] == 0

    # A failing recorder never breaks ingestion (best-effort ledger).
    failing = _Recorder(fail=True)
    stable2, _ = _service(ai_usage=failing)
    result2 = await stable2.process_batch([_item()])
    assert result2.completed
    assert not result2.failed


async def test_excluded_chat_completes_without_any_work() -> None:
    pseudonymization = _Pseudonymization([])
    stable, messages = _service(
        pseudonymization=pseudonymization, excluded=frozenset({"972559937256@c.us"})
    )
    item = _item(chat_id="972559937256@s.whatsapp.net")
    result = await stable.process_batch([item])
    assert result.completed == (item,)
    assert pseudonymization.requests == []
    assert not messages._messages


async def test_bot_chat_identity_resolves_and_pseudonymizes() -> None:
    """The shared canonicalization covers the Baileys path too: an
    @bot chat (WhatsApp's AI-assistant namespace) resolves instead of
    failing with ``chat_identity_invalid``, the missing sender falls
    back to the chat JID (the exact counterpart equivalence), and the
    message pseudonymizes and stores normally."""
    stable, messages = _service(
        registry=_Registry(labels={"867051314767696@bot": "P1"})
    )
    item = _item(chat_id="867051314767696@bot", sender_id=None)
    result = await stable.process_batch([item])
    assert not result.failed
    assert result.completed == (item,)
    stored = await messages.list_recent_for_chat(
        user_id="child-1", chat_id=_stored_chat(messages)
    )
    assert len(stored) == 1
    assert stored[0].chat_id.endswith("@bot")
    assert stored[0].sender_name == "P1"


async def test_wfm_exempt_baileys_keeps_original_names() -> None:
    pseudonymization = _Pseudonymization([])
    stable, messages = _service(
        pseudonymization=pseudonymization,
        settings=WahaStableIngestionSettings(
            wfm_exempt_user_ids=frozenset({"child-1"})
        ),
    )
    item = _item()
    result = await stable.process_batch([item])
    assert result.completed == (item,)
    assert not result.failed
    assert pseudonymization.requests == []
    stored = await messages.list_recent_for_chat(user_id="child-1", chat_id=CHAT)
    assert len(stored) == 1
    assert stored[0].sender_name == PUSH
    assert stored[0].text == item.event.text
