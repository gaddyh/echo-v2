"""GuardParentFeedbackHandler — Guard alert usefulness feedback callbacks.

Handles the strict ``guard:feedback:<scheduled_action_id>:yes|no`` quick-reply
namespace from Guard v2 alert templates. Runs as the first dispatch stage of
the 360dialog webhook so the entire namespace — including malformed payloads
— is consumed here and never reaches WaitingForMe feedback, onboarding,
commands, stateful flows, or the generic fallback.

Authorization model
-------------------
The deterministic action UUID and webhook authentication are NOT treated as
proof that a notification was delivered. A callback is accepted only when:

* the sender resolves to an existing user that is the EXACT intended
  recipient of the referenced scheduled action (``user_id``,
  ``payload.guardian_user_id`` and the recipient phone all match), and
* the specific outbound send is proven: the action's provider message ID
  (from its terminal result, or from the send's IdempotencyStore success
  outcome — which is persisted before the action is marked succeeded), and
  the actually-sent template was the v2 feedback template (persisted onto
  the action by the scheduler before the external send). When the provider
  supplies a reply context (``context.id``), it must equal the outbound
  message ID.

An IN_PROGRESS action (fast callback racing the result write) is accepted
only after a bounded wait for the IdempotencyStore success outcome. An
INDETERMINATE send has no provider ID and is rejected as unverifiable.

Eligibility window
------------------
A callback is accepted only while the notification is within the configured
feedback retention window (send time + ``GUARD_PARENT_FEEDBACK_RETENTION_DAYS``).
Once feedback records are purged by retention cleanup, a delayed callback
cannot recreate them — the original notification-recipient relationship is
the authorization basis, subject to account deletion and the retention
policy.

No LLM calls. No feedback event enters child monitoring or analysis.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from datetime import datetime, timedelta, timezone
from typing import Any, Protocol

from echo_v2.domain.guard_parent_feedback import GuardFeedbackRating
from echo_v2.domain.scheduling import (
    ScheduledAction,
    ScheduledActionStatus,
    ScheduledActionType,
)
from echo_v2.observability.privacy import correlation_id
from echo_v2.persistence.guard_parent_feedback_repositories import (
    GuardParentFeedbackRepository,
)
from echo_v2.persistence.scheduled_actions import ScheduledActionRepository
from echo_v2.ports.bot import BotEvent, BotEventType
from echo_v2.runtime.idempotency import IdempotencyStore, SuccessOutcome
from echo_v2.services.guard_feedback_ids import (
    is_guard_feedback_payload,
    parse_guard_feedback_payload,
    scheduled_action_id,
)

__all__ = ["GuardParentFeedbackHandler"]

_logger = logging.getLogger("echo_v2.services.guard_parent_feedback")

THANK_YOU_TEXT = "תודה על המשוב! 💜"

# Bounded wait for an in-flight send's idempotency outcome. The bot send
# HTTP timeout is 10s; 15s covers it with slack. On timeout the webhook
# fails so the provider retry re-enters the handler.
_IN_PROGRESS_WAIT_SECONDS = 15.0
_IN_PROGRESS_POLL_INTERVAL = 0.2

# Retention sweep cadence (mirrors the judge retention loop's hourly cadence).
_RETENTION_SWEEP_INTERVAL_SECONDS = 3600.0

_GUARD_KINDS = {
    "guard_parent_attention",
    "guard_exposure_alert",
    "guard_newsletter_alert",
}


class _UserResolver(Protocol):
    async def resolve(self, phone: str) -> tuple[str, str] | None: ...


class _FeedbackUow(Protocol):
    """The narrow unit-of-work surface the handler needs.

    ``PostgresUnitOfWork`` satisfies this structurally; tests use an
    in-memory equivalent. The shared session means the feedback row lock,
    the rating upsert, the negative-review job enqueue, and the thank-you
    ``create_once`` commit atomically.
    """

    @property
    def guard_parent_feedback(self) -> GuardParentFeedbackRepository: ...

    @property
    def scheduled_actions(self) -> ScheduledActionRepository: ...

    @property
    def guard_parent_feedback_reviews(self) -> Any: ...


class GuardParentFeedbackHandler:
    """Consume and durably record Guard parent usefulness feedback."""

    def __init__(
        self,
        *,
        user_resolver: _UserResolver,
        actions: ScheduledActionRepository,
        idempotency: IdempotencyStore[str],
        uow_factory: Callable[[], AbstractAsyncContextManager[_FeedbackUow]],
        feedback_template_names: set[str],
        retention_days: int,
        enabled: bool,
        thank_you_text: str = THANK_YOU_TEXT,
        thank_you_window_hours: int = 24,
        in_progress_wait_seconds: float = _IN_PROGRESS_WAIT_SECONDS,
        retention_sweep_interval_seconds: float = _RETENTION_SWEEP_INTERVAL_SECONDS,
        review_enabled: bool = False,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._user_resolver = user_resolver
        self._actions = actions
        self._idempotency = idempotency
        self._uow_factory = uow_factory
        self._feedback_template_names = set(feedback_template_names)
        self._retention_days = retention_days
        self._enabled = enabled
        self._thank_you_text = thank_you_text
        self._thank_you_window_hours = thank_you_window_hours
        self._in_progress_wait_seconds = in_progress_wait_seconds
        self._review_enabled = review_enabled
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._retention_sweep_interval_seconds = retention_sweep_interval_seconds

    @property
    def enabled(self) -> bool:
        return self._enabled

    # --- retention ----------------------------------------------------------

    async def cleanup_expired_feedback(self) -> int:
        """Bounded retention sweep for feedback metadata.

        Gated on the retention configuration (``retention_days > 0``), NOT
        on the handler or template-rollout flags: cleanup must continue
        while feedback data exists under a valid retention configuration —
        including after template rollout is disabled (delayed-callback
        window) or processing is turned off.

        Semantics are compatible with the callback eligibility window:
        eligibility ends at ``send time + retention_days`` while rows are
        purged at ``persisted/updated time + retention_days``; because a
        record is always persisted at or after the notification's send
        time, a row is never purged while its callback is still eligible.
        """
        if self._retention_days <= 0:
            return 0
        cutoff = self._clock() - timedelta(days=self._retention_days)
        async with self._uow_factory() as uow:
            deleted = await uow.guard_parent_feedback.delete_expired(
                cutoff=cutoff, limit=500
            )
        if deleted:
            _logger.info(
                "guard parent feedback retention sweep deleted_rows=%d", deleted
            )
        return deleted

    async def run_feedback_retention_loop(self) -> None:  # pragma: no cover
        """Periodic retention sweep (mirrors the judge retention loop)."""
        while True:
            try:
                await self.cleanup_expired_feedback()
            except asyncio.CancelledError:
                raise
            except Exception:
                _logger.exception("guard parent feedback retention cleanup failed")
            await asyncio.sleep(self._retention_sweep_interval_seconds)

    async def handle(self, event: BotEvent) -> bool:
        """Handle one bot event. Returns ``True`` when consumed.

        The entire ``guard:feedback:`` namespace is consumed — including
        malformed and rejected payloads — so it never leaks into unrelated
        handlers. Raises on transient failure (e.g. an in-flight send whose
        outcome is not yet resolvable) so the webhook fails and the
        provider retry re-enters.
        """
        payload = event.button_payload or event.button_id
        if event.type is not BotEventType.BUTTON_REPLY:
            return False
        if not is_guard_feedback_payload(payload):
            return False
        if not self._enabled:
            _logger.info("guard feedback callback ignored (disabled)")
            return True
        parsed = parse_guard_feedback_payload(payload)
        if parsed is None:
            _logger.info("guard feedback callback malformed")
            return True
        action_id, helpful = parsed
        await self._process(event, action_id, helpful)
        return True

    # --- processing ---------------------------------------------------------

    async def _process(self, event: BotEvent, action_id: Any, helpful: bool) -> None:
        phone_hash = _safe_correlation_id(event.user_phone)
        notification_action_id = str(action_id)

        user_info = await self._user_resolver.resolve(event.user_phone)
        if user_info is None:
            _logger.info("guard feedback rejected reason=unknown_sender")
            return
        guardian_user_id = user_info[0]

        action = await self._actions.get(notification_action_id)
        if action is None:
            _logger.info("guard feedback rejected reason=unknown_action")
            return
        if not self._is_feedback_notification(action):
            _logger.info("guard feedback rejected reason=not_feedback_action")
            return
        # Explicit terminal-status rejection, independent of any provider
        # message ID presence: a FAILED or CANCELLED notification never
        # reached the guardian (or was withdrawn before sending).
        if action.status in (
            ScheduledActionStatus.FAILED,
            ScheduledActionStatus.CANCELLED,
        ):
            _logger.info(
                "guard feedback rejected reason=action_terminal status=%s",
                action.status.value,
            )
            return
        if action.user_id != guardian_user_id:
            _logger.info("guard feedback rejected reason=not_recipient")
            return
        if str(action.payload.get("guardian_user_id", "")) != guardian_user_id:
            _logger.info("guard feedback rejected reason=guardian_mismatch")
            return
        if _digits(action.payload.get("chat_id", "")) != _digits(event.user_phone):
            _logger.info("guard feedback rejected reason=recipient_mismatch")
            return

        now = self._clock()
        if not self._within_eligibility_window(action, now):
            _logger.info("guard feedback rejected reason=retention_window_expired")
            return
        if (
            event.timestamp is not None
            and action.created_at is not None
            and event.timestamp < action.created_at
        ):
            _logger.info("guard feedback rejected reason=timestamp_before_action")
            return

        provider_message_id = await self._resolve_provider_message_id(action)
        if provider_message_id is None:
            _logger.info("guard feedback rejected reason=send_not_proven")
            return
        if action.status is ScheduledActionStatus.INDETERMINATE:
            # Agreed stronger proof for an indeterminate send: an
            # independent success record (the idempotency outcome above)
            # AND a matching inbound reply context. Either alone — or a
            # webhook-authenticated payload without context — is not proof
            # that this specific notification was delivered.
            if (
                event.reply_to_message_id is None
                or event.reply_to_message_id != provider_message_id
            ):
                _logger.info(
                    "guard feedback rejected reason=indeterminate_context_unproven"
                )
                return
        elif event.reply_to_message_id is not None and (
            event.reply_to_message_id != provider_message_id
        ):
            _logger.info("guard feedback rejected reason=context_mismatch")
            return

        # Re-read the action: the scheduler persisted the actually-sent
        # template onto the payload before the external send, so by the
        # time an idempotency success exists the metadata is durable.
        refreshed = await self._actions.get(notification_action_id)
        if refreshed is not None:
            action = refreshed
        selected_template = str(action.payload.get("selected_template", ""))
        if selected_template not in self._feedback_template_names:
            _logger.info("guard feedback rejected reason=template_not_feedback")
            return

        rating = (
            GuardFeedbackRating.HELPFUL if helpful else GuardFeedbackRating.NOT_HELPFUL
        )
        kind = str(action.payload.get("kind", ""))
        if kind == "guard_parent_attention":
            guard_type = "security"
        elif kind == "guard_newsletter_alert":
            guard_type = "newsletter"
        else:
            guard_type = "exposure"
        assessment_id = action.payload.get("assessment_id") or action.payload.get(
            "exposure_assessment_id"
        )
        child_user_id = str(action.payload.get("child_user_id", ""))
        guardian_phone = str(action.payload.get("chat_id", ""))
        _logger.info(
            "guard feedback accepted phone_hash=%s guard_type=%s rating=%s",
            phone_hash,
            guard_type,
            rating.value,
        )
        await self._persist_and_schedule_thank_you(
            notification_action_id=notification_action_id,
            guardian_user_id=guardian_user_id,
            child_user_id=child_user_id,
            guard_type=guard_type,
            assessment_id=str(assessment_id) if assessment_id else None,
            rating=rating,
            event=event,
            guardian_phone=guardian_phone,
        )

    def _is_feedback_notification(self, action: ScheduledAction) -> bool:
        if action.type is not ScheduledActionType.SEND_BOT_MESSAGE:
            return False
        if str(action.payload.get("kind", "")) not in _GUARD_KINDS:
            return False
        return bool(action.payload.get("guard_feedback_enabled"))

    def _within_eligibility_window(
        self, action: ScheduledAction, now: datetime
    ) -> bool:
        """The notification feedback eligibility window.

        Consistent with the retention cleanup: base time is the actual send
        time (``executed_at``) when present, otherwise the action's
        creation. A delayed callback after the window is rejected even when
        the scheduled action row still exists, so purged feedback records
        cannot be recreated.
        """
        base = action.executed_at or action.created_at
        if base is None:
            return False
        if base.tzinfo is None:
            base = base.replace(tzinfo=timezone.utc)
        return now <= base + timedelta(days=self._retention_days)

    async def _resolve_provider_message_id(self, action: ScheduledAction) -> str | None:
        """Prove the specific outbound send and return its provider message ID.

        Prefers the action's terminal result. For an in-flight action,
        boundedly waits for the send's idempotency outcome — the executor
        persists it before ``SchedulingService`` marks the action
        succeeded. An indeterminate or failed send has no provider ID and
        is rejected as unverifiable. Raises ``TimeoutError`` when an
        in-flight send's outcome is not resolvable in time so the webhook
        fails and the provider retry re-enters.
        """
        result = action.result or {}
        provider_message_id = result.get("provider_message_id")
        if provider_message_id:
            return str(provider_message_id)

        idempotency_key = str(
            action.payload.get("idempotency_key")
            or f"bot:send:{action.user_id}:{action.id}"
        )
        if action.status is ScheduledActionStatus.IN_PROGRESS:
            return await self._wait_for_send_outcome(idempotency_key)
        # Not in flight: a single lookup — only a success outcome (e.g. a
        # stale-lease-recovered send that actually completed before its
        # terminal result write) proves the send. An unsent PENDING action
        # has no outcome and is rejected.
        outcome = await self._idempotency.get(idempotency_key)
        if isinstance(outcome, SuccessOutcome):
            return str(outcome.value) if outcome.value else None
        return None

    async def _wait_for_send_outcome(self, idempotency_key: str) -> str | None:
        """Boundedly wait for an in-flight send's terminal idempotency outcome.

        The deadline uses the real clock (not the injectable business
        clock) so a fixed test clock can never stall the loop.
        """
        deadline = datetime.now(timezone.utc) + timedelta(
            seconds=self._in_progress_wait_seconds
        )
        while True:
            outcome = await self._idempotency.get(idempotency_key)
            if isinstance(outcome, SuccessOutcome):
                return str(outcome.value) if outcome.value else None
            if outcome is not None:
                # Permanent failure or indeterminate — no provable send.
                return None
            if datetime.now(timezone.utc) >= deadline:
                raise TimeoutError("guard feedback send outcome not yet resolvable")
            await asyncio.sleep(_IN_PROGRESS_POLL_INTERVAL)

    async def _persist_and_schedule_thank_you(
        self,
        *,
        notification_action_id: str,
        guardian_user_id: str,
        child_user_id: str,
        guard_type: str,
        assessment_id: str | None,
        rating: GuardFeedbackRating,
        event: BotEvent,
        guardian_phone: str,
    ) -> None:
        """One atomic transaction: event + effective rating + one thank-you."""
        now = self._clock()
        async with self._uow_factory() as uow:
            effective = await uow.guard_parent_feedback.record_response(
                notification_action_id=notification_action_id,
                guardian_user_id=guardian_user_id,
                child_user_id=child_user_id,
                guard_type=guard_type,
                assessment_id=assessment_id,
                rating=rating,
                inbound_message_id=event.event_id,
                provider_timestamp=event.timestamp,
            )
            if self._review_enabled and rating is GuardFeedbackRating.NOT_HELPFUL:
                # Durable review intent for every distinct negative click.
                # Idempotent on the inbound message ID — a repeated webhook
                # delivery enqueues nothing, and distinct clicks are each
                # tracked. Jobs survive a later rating change: the worker
                # exposes the updated feedback state on the review run.
                await uow.guard_parent_feedback_reviews.enqueue_negative_review(
                    inbound_message_id=event.event_id,
                    notification_action_id=notification_action_id,
                    guardian_user_id=guardian_user_id,
                    child_user_id=child_user_id,
                    guard_type=guard_type,
                    assessment_id=assessment_id,
                )
            if not effective.thank_you_scheduled:
                request_id = (
                    f"guard-parent-feedback-thankyou:{notification_action_id}"
                    f":{guardian_user_id}"
                )
                window_base = event.timestamp or now
                thank_you = ScheduledAction(
                    id=scheduled_action_id(guardian_user_id, request_id),
                    user_id=guardian_user_id,
                    type=ScheduledActionType.SEND_BOT_MESSAGE,
                    execute_at_utc=now,
                    timezone="UTC",
                    status=ScheduledActionStatus.PENDING,
                    payload={
                        "kind": "guard_parent_feedback_thank_you",
                        "chat_id": guardian_phone,
                        "guardian_user_id": guardian_user_id,
                        "notification_action_id": notification_action_id,
                        "message": self._thank_you_text,
                        "idempotency_key": (
                            f"guard-parent-feedback-thankyou:{request_id}"
                        ),
                        "expires_at": (
                            window_base + timedelta(hours=self._thank_you_window_hours)
                        ).isoformat(),
                    },
                )
                await uow.scheduled_actions.create_once(thank_you)
                await uow.guard_parent_feedback.mark_thank_you_scheduled(
                    notification_action_id=notification_action_id,
                    guardian_user_id=guardian_user_id,
                )


def _digits(value: str) -> str:
    """Compare phone numbers by digits only (E.164 / wa_id / + prefixes)."""
    return "".join(ch for ch in value if ch.isdigit())


def _safe_correlation_id(value: str) -> str:
    try:
        return correlation_id(value)
    except RuntimeError:
        return "unavailable"
