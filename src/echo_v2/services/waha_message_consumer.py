"""Consume durable WAHA inbox rows into Echo chat ingestion.

The WAHA analogue of :class:`BaileysMessageConsumer`: claim pending rows →
parse the GOWS envelope into the provider-neutral message contract →
resolve the WAHA session to an Echo user via ``whatsapp_connections``
(provider ``waha``) → :meth:`ChatIngestionService.ingest_message` →
complete the claim (revision-guarded). Analysis, media enrichment and
transcription happen in the standard workers afterwards, exactly like the
Baileys flow.

Edit outcomes are explicit and machine-readable: an applicable edit is
APPLIED to its target (``applied``/``stale``/``missing`` — the last one
retried durably through the claim/lease machinery with a
retry-exhausted diagnostic when the attempts run out), while an edit
that can never be applied (an unresolvable target identifier,
end-to-end-encrypted replacement content, an unsupported content
format, a malformed payload) completes its claim with a distinct
``edit_*`` outcome code and a pipeline event — never counted as
history-sync or contentless protocol traffic. Every terminal edit
outcome records its event BEFORE completing the claim (durable-by-
ordering: a crash or telemetry failure leaves the row retryable, never
a silently missing diagnostic).
"""

from __future__ import annotations

import asyncio
import logging
import socket
import time

from echo_v2.domain.pipeline_event import PipelineEvent
from echo_v2.domain.waha import ClaimedWahaMessage
from echo_v2.persistence.pipeline_events import PipelineEventRepository
from echo_v2.persistence.waha_event_inbox import WahaEventInboxRepository
from echo_v2.persistence.whatsapp_connections import WhatsAppConnectionRepository
from echo_v2.ports.whatsapp import ProviderMessageEvent
from echo_v2.services.chat_ingestion import ChatIngestionService
from echo_v2.services.waha_messages import parse_envelope

__all__ = ["WahaMessageConsumer"]

_logger = logging.getLogger("echo_v2.services.waha_message_consumer")

_PROVIDER = "waha"


def _chat_namespace(chat_id: str) -> str:
    """The non-identifying chat classification for edit diagnostics."""
    if chat_id.endswith("@newsletter"):
        return "newsletter"
    if chat_id.endswith("@g.us"):
        return "group"
    if chat_id.endswith("@bot"):
        return "bot"
    if chat_id.endswith("@broadcast"):
        return "broadcast"
    if chat_id.endswith("@lid"):
        return "lid"
    return "private"


class WahaMessageConsumer:
    def __init__(
        self,
        repository: WahaEventInboxRepository,
        connections: WhatsAppConnectionRepository,
        ingestion_service: ChatIngestionService,
        *,
        poll_interval_seconds: float = 1.0,
        batch_size: int = 50,
        lease_seconds: int = 60,
        max_attempts: int = 10,
        backlog_alert_seconds: float = 3600.0,
        backlog_check_interval_seconds: float = 60.0,
        worker_id: str | None = None,
        pipeline_events: PipelineEventRepository | None = None,
    ) -> None:
        self._repository = repository
        self._connections = connections
        self._ingestion = ingestion_service
        self._poll_interval_seconds = poll_interval_seconds
        self._batch_size = batch_size
        self._lease_seconds = lease_seconds
        self._max_attempts = max_attempts
        self._backlog_alert_seconds = backlog_alert_seconds
        self._backlog_check_interval_seconds = backlog_check_interval_seconds
        self._worker_id = worker_id or f"echo-waha-message-{socket.gethostname()}"
        self._pipeline_events = pipeline_events
        self._last_backlog_check = 0.0

    async def _record_event(self, event: PipelineEvent) -> None:
        """Best-effort edit telemetry; never breaks the consumer loop.

        Metadata carries only outcome codes, counts and namespace
        classifications — never message content, raw JIDs or other
        sensitive data.
        """
        if self._pipeline_events is None:
            return
        try:
            await self._pipeline_events.record(event)
        except Exception:
            _logger.exception(
                "waha edit telemetry failed event_name=%s", event.event_name
            )

    async def _record_edit_outcome_event(self, event: PipelineEvent) -> None:
        """Durably record an edit-outcome diagnostic.

        Unlike best-effort telemetry, a FAILURE here propagates: the
        claim is not completed, the row stays retryable and visibly
        failed, so an unresolved edit can never silently disappear from
        the operational counters (a crash between recording and
        completion replays the event at-least-once — the retry may
        then record a ``stale`` outcome instead of ``applied`` when the
        edit's ordering guard makes the re-application a no-op).
        A consumer without a telemetry sink (``pipeline_events=None``)
        skips the event — there is nothing to make durable.
        """
        if self._pipeline_events is None:
            return
        await self._pipeline_events.record(event)

    async def _warn_on_stale_backlog(self, now: float) -> None:
        """Media CDN URLs expire (~hours): a growing pending age is urgent.

        Throttled to one check per ``backlog_check_interval_seconds``.
        """
        if now - self._last_backlog_check < self._backlog_check_interval_seconds:
            return
        self._last_backlog_check = now
        try:
            pending, failed, oldest_age = await self._repository.backlog_stats()
        except Exception:
            _logger.warning("waha backlog stats query failed", exc_info=True)
            return
        if oldest_age is not None and oldest_age > self._backlog_alert_seconds:
            _logger.warning(
                "waha inbox backlog aging pending=%d failed=%d oldest_age_seconds=%.0f "
                "threshold_seconds=%.0f — media CDN URLs may expire before processing",
                pending,
                failed,
                oldest_age,
                self._backlog_alert_seconds,
            )

    async def _complete_edit_outcome(
        self, item: ClaimedWahaMessage, event: ProviderMessageEvent
    ) -> None:
        """Complete the claim of an edit that can never be applied.

        The parser already classified the row (the ``edit_*`` outcome
        code on ``suppress_reason``); the claim completes durably with
        that explicit outcome, a structured log line and a diagnostic
        pipeline event — the row is never routed, never retried (the
        classification is deterministic for the stored payload) and
        never counted as history-sync or contentless traffic. The event
        is recorded BEFORE the completion (durable-by-ordering): a
        crash or telemetry failure between the two leaves the row
        retryable instead of silently dropping the diagnostic.
        """
        outcome = event.suppress_reason
        assert outcome is not None
        await self._record_edit_outcome_event(
            PipelineEvent(
                event_name="waha.edit.outcome",
                pipeline="waha_ingestion",
                status=outcome,
                metadata={"chat_namespace": _chat_namespace(event.chat_id)},
            )
        )
        if not await self._repository.complete_claimed(item):
            raise RuntimeError(
                "WAHA message claim was lost or the revision advanced before completion"
            )
        _logger.info(
            "waha message edit completed with diagnostic outcome "
            "session=%s message_id=%s outcome=%s",
            item.message.session,
            item.message.message_id,
            outcome,
        )

    async def run_once(self) -> int:
        claimed = await self._repository.claim_pending(
            self._worker_id,
            batch_size=self._batch_size,
            lease_seconds=self._lease_seconds,
            max_attempts=self._max_attempts,
        )
        processed = 0
        if claimed:
            _logger.info("waha message batch claimed count=%d", len(claimed))
        suppressed_items: list[ClaimedWahaMessage] = []
        for item in claimed:
            try:
                event = parse_envelope(item.message)
                if (
                    event.suppress_reason is not None
                    and event.suppress_reason.startswith("edit_")
                ):
                    # An edit that can never be applied (missing target
                    # identifier, encrypted replacement content,
                    # unsupported content format, malformed payload):
                    # durably received, completed with an EXPLICIT
                    # machine-readable outcome code and a diagnostic
                    # event — never routed, never counted as history
                    # sync or contentless protocol traffic. Retrying is
                    # pointless (the classification is deterministic for
                    # the stored payload). Recovery sources: legacy mode
                    # retains the complete raw envelope in the inbox
                    # row; stable mode retains only the privacy-safe
                    # ``EchoStable.edit_recovery`` fields (the agent
                    # deletes its GOWS-side rows after ACK — Echo's
                    # inbox row is the only copy).
                    await self._complete_edit_outcome(item, event)
                    processed += 1
                    continue
                if event.suppress_reason is not None:
                    # Stable-mode sanitized payload suppression marker
                    # (e.g. the Echo bot's own excluded service chat):
                    # durably received, never routed — same completion
                    # path as history sync.
                    suppressed_items.append(item)
                    continue
                if event.is_history_sync:
                    # History-sync replays are suppressed before persistence:
                    # no message row, no analysis scheduling, no media
                    # enrichment. The claims are bulk-completed below so a
                    # multi-thousand-row sync drains in a handful of
                    # statements instead of a round-trip per row.
                    suppressed_items.append(item)
                    continue
                if event.edit_target_id is not None:
                    # A MESSAGE_EDIT: applied to its target message in
                    # place (ordered — only a same-or-newer edit wins) and
                    # the target re-enters the analysis batch. ``stale``
                    # (a newer edit already won) completes the claim;
                    # ``missing`` (the original is not persisted yet) is
                    # RETRIED through the claim/lease machinery — an
                    # edit is never silently dropped, and a permanently
                    # missing target surfaces as a visible failed row
                    # plus a retry-exhausted diagnostic event. Every
                    # terminal outcome (applied/stale) records its
                    # structured outcome event BEFORE the claim
                    # completes, so a crash or telemetry failure never
                    # drops it from the operational counters.
                    connection = await self._connections.get_by_provider_id(
                        _PROVIDER, item.message.session
                    )
                    if connection is None or connection.id is None:
                        raise ValueError(
                            "unknown Echo WAHA connection — link the session with "
                            "scripts/link_waha_session.py"
                        )
                    status = await self._ingestion.apply_message_edit(
                        event,
                        user_id=connection.user_id,
                        connection_id=connection.id,
                    )
                    if status == "missing":
                        if item.attempt_count >= self._max_attempts:
                            # The exhaustion diagnostic is recorded
                            # BEFORE the terminal failure marking —
                            # durable-by-ordering, exactly like the
                            # outcome events.
                            await self._record_edit_outcome_event(
                                PipelineEvent(
                                    event_name="waha.edit.retry_exhausted",
                                    pipeline="waha_ingestion",
                                    status="failed",
                                    metadata={
                                        "outcome": "edit_missing_original",
                                        "attempt_count": item.attempt_count,
                                        "chat_namespace": _chat_namespace(
                                            event.chat_id
                                        ),
                                    },
                                )
                            )
                            _logger.warning(
                                "waha edit retry exhausted session=%s message_id=%s "
                                "attempts=%d — the target message never arrived",
                                item.message.session,
                                item.message.message_id,
                                item.attempt_count,
                            )
                        await self._repository.mark_failed(
                            item,
                            "edit target not yet ingested — will retry",
                        )
                        continue
                    await self._record_edit_outcome_event(
                        PipelineEvent(
                            event_name="waha.edit.outcome",
                            pipeline="waha_ingestion",
                            status=status,
                            metadata={
                                "chat_namespace": _chat_namespace(event.chat_id),
                                "empty_content": status == "applied"
                                and event.text == "",
                            },
                        )
                    )
                    if not await self._repository.complete_claimed(item):
                        raise RuntimeError(
                            "WAHA message claim was lost or the revision advanced "
                            "before completion"
                        )
                    processed += 1
                    _logger.info(
                        "waha message edit applied session=%s message_id=%s status=%s",
                        item.message.session,
                        item.message.message_id,
                        status,
                    )
                    continue
                connection = await self._connections.get_by_provider_id(
                    _PROVIDER, item.message.session
                )
                if connection is None or connection.id is None:
                    raise ValueError(
                        "unknown Echo WAHA connection — link the session with "
                        "scripts/link_waha_session.py"
                    )
                await self._ingestion.ingest_message(
                    event,
                    user_id=connection.user_id,
                    connection_id=connection.id,
                )
                if not await self._repository.complete_claimed(item):
                    raise RuntimeError(
                        "WAHA message claim was lost or the revision advanced "
                        "before completion"
                    )
                processed += 1
                _logger.info(
                    "waha message processing complete session=%s message_id=%s",
                    item.message.session,
                    item.message.message_id,
                )
            except Exception as exc:  # noqa: BLE001 - one bad row must not abort the batch
                _logger.warning(
                    "waha message processing failed session=%s message_id=%s "
                    "error_type=%s",
                    item.message.session,
                    item.message.message_id,
                    type(exc).__name__,
                )
                await self._repository.mark_failed(item, str(exc))
        completed_suppressed = 0
        if suppressed_items:
            completed_suppressed = await self._repository.complete_claimed_many(
                suppressed_items
            )
            _logger.info(
                "waha history-sync envelopes suppressed count=%d completed=%d",
                len(suppressed_items),
                completed_suppressed,
            )
        return processed + completed_suppressed

    async def run_loop(self) -> None:
        while True:
            try:
                await self._warn_on_stale_backlog(time.monotonic())
                processed = await self.run_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                _logger.exception("WAHA message consumer loop error")
                processed = 0
            if processed == 0:
                await asyncio.sleep(self._poll_interval_seconds)
