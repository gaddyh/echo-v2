"""Consume durable Baileys message events into Echo chat ingestion."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import socket

from echo_v2.integrations.baileys.events import BaileysMessageEvent
from echo_v2.persistence.baileys_events import (
    BaileysEventRepository,
    BaileysMessageEnvelope,
    ClaimedBaileysEvent,
)
from echo_v2.services.baileys_stable_ingestion import (
    CHUNK_NOT_ATTEMPTED,
    BaileysStableIngestionService,
    BaileysStableItem,
)
from echo_v2.services.chat_ingestion import ChatIngestionService

__all__ = ["BaileysMessageConsumer"]

_logger = logging.getLogger("echo_v2.services.baileys_message_consumer")

#: Claim-lease renewal cadence for the stable path: a fraction of the
#: lease so a slow pseudonymization model call can never expire a live
#: worker's claim (the touch keeps extending it while the batch runs).
_RENEWAL_LEASE_FRACTION = 3.0


class BaileysMessageConsumer:
    def __init__(
        self,
        repository: BaileysEventRepository,
        ingestion_service: ChatIngestionService,
        *,
        poll_interval_seconds: float = 1.0,
        batch_size: int = 50,
        lease_seconds: int = 60,
        max_attempts: int = 10,
        worker_id: str | None = None,
        stable_ingestion: BaileysStableIngestionService | None = None,
    ) -> None:
        self._repository = repository
        self._ingestion = ingestion_service
        self._poll_interval = poll_interval_seconds
        self._batch_size = batch_size
        self._lease_seconds = lease_seconds
        self._max_attempts = max_attempts
        self._worker_id = worker_id or f"echo-baileys-message-{socket.gethostname()}"
        # Stable-pseudonymized mode only (None in legacy — the loop
        # below is byte-identical to the historical consumer).
        self._stable = stable_ingestion

    async def run_once(self) -> int:
        claimed = await self._repository.claim_batch(
            self._worker_id,
            batch_size=self._batch_size,
            lease_seconds=self._lease_seconds,
            max_attempts=self._max_attempts,
            event_type="message",
        )
        if not claimed:
            return 0
        if self._stable is not None:
            return await self._run_stable(claimed)
        processed = 0
        if claimed:
            _logger.info("baileys message batch claimed count=%d", len(claimed))
        for item in claimed:
            try:
                if not isinstance(item.event, BaileysMessageEnvelope):
                    raise TypeError(
                        "message consumer received a connection-state event"
                    )
                event = BaileysMessageEvent.from_payload(item.event.payload)
                _logger.info(
                    "baileys message processing start event_id=%s provider_message_id=%s chat_id=%s kind=%s",
                    item.event.event_id,
                    event.provider_message_id,
                    event.chat_id,
                    event.kind.value,
                )
                resolved = await self._repository.resolve_message_user(event)
                if resolved is None:
                    raise ValueError("unknown Echo Baileys connection")
                user_id, connection_id = resolved
                await self._ingestion.ingest_message(
                    event,
                    user_id=user_id,
                    connection_id=connection_id,
                )
                if not await self._repository.complete_claimed_event(item):
                    raise RuntimeError(
                        "Baileys message claim was lost before completion"
                    )
                processed += 1
                _logger.info(
                    "baileys message processing complete event_id=%s",
                    item.event.event_id,
                )
            except Exception as exc:
                _logger.exception(
                    "Baileys message event processing failed event_id=%s",
                    item.event.event_id,
                )
                await self._repository.mark_failed(
                    item.event.event_id,
                    item.worker_id,
                    str(exc),
                )
        return processed

    async def _run_stable(
        self,
        claimed: list[ClaimedBaileysEvent],
    ) -> int:
        """The stable-pseudonymized path: the same claim/ledger/complete
        semantics, with every message pseudonymized BEFORE it reaches
        ``ChatIngestionService`` (see
        ``services/baileys_stable_ingestion.py``). Raw payloads, chat
        ids and sender identities are never logged on this path — only
        counts and sanitized failure codes.
        """
        items: list[BaileysStableItem] = []
        rejected: list[tuple[str, str]] = []
        for item in claimed:
            try:
                if not isinstance(item.event, BaileysMessageEnvelope):
                    raise TypeError(
                        "message consumer received a connection-state event"
                    )
                event = BaileysMessageEvent.from_payload(item.event.payload)
                resolved = await self._repository.resolve_message_user(event)
                if resolved is None:
                    raise ValueError("unknown Echo Baileys connection")
                items.append(
                    BaileysStableItem(
                        claimed=item,
                        event=event,
                        user_id=resolved[0],
                        connection_id=resolved[1],
                    )
                )
            except Exception as exc:  # noqa: BLE001 - sanitized code only
                _logger.error(
                    "baileys stable event rejected error_type=%s",
                    type(exc).__name__,
                )
                rejected.append((item.event.event_id, f"error_{type(exc).__name__}"))
        _logger.info(
            "baileys stable message batch claimed count=%d resolved=%d rejected=%d",
            len(claimed),
            len(items),
            len(rejected),
        )
        renewal = asyncio.create_task(
            self._renew_claims([item.event.event_id for item in claimed])
        )
        try:
            assert self._stable is not None  # _run_stable is stable-only
            result = await self._stable.process_batch(items) if items else None
        finally:
            renewal.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await renewal
        processed = 0
        if result is not None:
            for stable_item in result.completed:
                if await self._repository.complete_claimed_event(stable_item.claimed):
                    processed += 1
                else:
                    await self._repository.mark_failed(
                        stable_item.claimed.event.event_id,
                        stable_item.claimed.worker_id,
                        "claim_lost_after_stable_ingestion",
                    )
            for stable_item, code in result.failed:
                await self._repository.mark_failed(
                    stable_item.claimed.event.event_id,
                    stable_item.claimed.worker_id,
                    code,
                )
            for stable_item in result.deferred:
                # Never examined (an earlier chunk of their chat held):
                # deferred WITHOUT consuming a retry attempt — the
                # ledger's re-claim retries them as soon as their chat
                # recovers, and only examined attempts count against
                # the attempt cap.
                await self._repository.defer_claimed(
                    stable_item.claimed.event.event_id,
                    stable_item.claimed.worker_id,
                    CHUNK_NOT_ATTEMPTED,
                )
        for event_id, code in rejected:
            await self._repository.mark_failed(event_id, self._worker_id, code)
        _logger.info(
            "baileys stable message batch complete processed=%d failed=%d"
            " deferred=%d model_calls=%d pseudonymize_ms=%.0f",
            processed,
            (len(result.failed) + len(rejected))
            if result is not None
            else len(rejected),
            len(result.deferred) if result is not None else 0,
            result.model_calls if result is not None else 0,
            result.pseudonymize_ms if result is not None else 0.0,
        )
        return processed

    async def _renew_claims(self, event_ids: list[str]) -> None:
        """Keep the claimed events' lease alive while a stable batch runs.

        Pseudonymization model calls can outlast the claim lease; the
        renewal extends ``claimed_at`` for events still claimed by this
        worker (a stolen or completed claim is never resurrected).
        Touches immediately and then on every cadence — an early touch
        is harmless (the claim was just made). A renewal failure is
        logged sanitized and retried on the next cadence — the lease,
        not the renewal, is the safety net.
        """
        interval = max(1.0, self._lease_seconds / _RENEWAL_LEASE_FRACTION)
        while True:
            try:
                await self._repository.touch_claims(event_ids, self._worker_id)
            except Exception as exc:  # noqa: BLE001 - sanitized code only
                _logger.warning(
                    "baileys stable claim renewal failed error_type=%s",
                    type(exc).__name__,
                )
            await asyncio.sleep(interval)

    async def run_loop(self) -> None:
        while True:
            try:
                processed = await self.run_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                _logger.exception("Baileys message consumer loop error")
                processed = 0
            if processed == 0:
                await asyncio.sleep(self._poll_interval)
