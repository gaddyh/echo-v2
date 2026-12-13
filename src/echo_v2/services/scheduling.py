"""SchedulingService — create, execute, and manage scheduled actions.

The service is the trust-critical core of Step 1 (Scheduled). It:

* Creates ``ScheduledAction`` rows in the repository (PENDING).
* Executes due actions through :func:`echo_v2.runtime.executor.execute`
  with ``EXTERNAL_WRITE`` policy and an idempotency key derived from the
  action id — so a restart or retry **never sends the same WhatsApp
  message twice**.
* Resolves the user's WhatsApp connection at execution time (not at
  creation time), so re-pairing or re-provisioning between scheduling
  and execution is handled naturally.
* Records terminal status (SUCCEEDED / FAILED / INDETERMINATE) and the
  provider message id for delivery tracking.

The idempotency key is ``whatsapp:send:{user_id}:{action_id}``. This is the
*logical message identity*: all retries/restarts of the same scheduled
action use the same key. If the send already succeeded, the idempotency
store short-circuits and returns the cached ``provider_message_id``
without calling the provider again. If the previous attempt was
indeterminate, the store replays the indeterminate outcome (raises
:class:`IndeterminateError`) — we do not blindly retry.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any
from uuid import NAMESPACE_URL, uuid4, uuid5

from langsmith import traceable

from echo_v2.domain.scheduling import (
    ScheduledAction,
    ScheduledActionStatus,
    ScheduledActionType,
)
from echo_v2.observability.sanitizers import (
    safe_bot_send_inputs,
    safe_bot_send_output,
)
from echo_v2.observability.tracing import tracing_client
from echo_v2.persistence.scheduled_actions import ScheduledActionRepository
from echo_v2.persistence.whatsapp_connections import (
    WhatsAppConnectionRepository,
)
from echo_v2.ports.bot import BotChannel
from echo_v2.ports.whatsapp import ConnectionRef, WhatsAppMessaging
from echo_v2.runtime.context import RunContext
from echo_v2.runtime.errors import IndeterminateError, PermanentError
from echo_v2.runtime.events import NO_OP_SINK, EventSink
from echo_v2.runtime.executor import execute
from echo_v2.runtime.idempotency import IdempotencyStore
from echo_v2.runtime.policy import EXTERNAL_WRITE

__all__ = ["SchedulingService"]

_logger = logging.getLogger("echo_v2.services.scheduling")


@dataclass(frozen=True)
class _SendInput:
    """Input to the send operation passed through ``runtime.execute``."""

    connection: ConnectionRef
    chat_id: str
    message: str


@dataclass(frozen=True)
class _BotSendInput:
    """Input to a bot-channel send passed through ``runtime.execute``.

    Two modes:
    * Free-text interactive send (default): ``message`` + optional
      ``buttons``.
    * Template send: ``template`` set to a dict with ``name``, ``language``,
      ``body_params``, and optional ``url_suffix``. Used by the snooze
      reminder so it can be delivered outside the 24-hour session window.
    """

    chat_id: str
    message: str
    buttons: list[dict[str, Any]] | None = None
    template: dict[str, Any] | None = None


class SchedulingService:
    """Create and execute scheduled WhatsApp messages."""

    def __init__(
        self,
        action_repo: ScheduledActionRepository,
        connection_repo: WhatsAppConnectionRepository,
        messaging: WhatsAppMessaging,
        idempotency_store: IdempotencyStore[str],
        event_sink: EventSink | None = None,
        bot_channel: BotChannel | None = None,
        send_validator: Any | None = None,
        guard_send_validator: Any | None = None,
        baileys_event_repo: Any | None = None,
    ) -> None:
        self._action_repo = action_repo
        self._connection_repo = connection_repo
        self._messaging = messaging
        self._idempotency_store = idempotency_store
        self._event_sink = event_sink or NO_OP_SINK
        self._bot_channel = bot_channel
        self._send_validator = send_validator
        self._guard_send_validator = guard_send_validator
        self._baileys_event_repo = baileys_event_repo
        self._guard_feedback_template_active: Any | None = None

    def set_guard_send_validator(self, validator: Any) -> None:
        self._guard_send_validator = validator

    def set_guard_feedback_template_active(self, active: Any) -> None:
        """Set the callable deciding whether feedback-enabled (v2) Guard
        templates are currently effective.

        Called at scheduler execution time so already-queued v2 actions fall
        back to their embedded old template when feedback handling is
        disabled or its configuration is invalid — no feedback buttons are
        sent without a functioning callback handler.
        """
        self._guard_feedback_template_active = active

    async def _guard_feedback_templates_active(self) -> bool:
        if self._guard_feedback_template_active is None:
            return False
        return bool(self._guard_feedback_template_active())

    async def create(
        self,
        user_id: str,
        type: ScheduledActionType,
        execute_at_utc: datetime,
        timezone_name: str,
        payload: dict[str, Any],
    ) -> ScheduledAction:
        """Create and persist a new PENDING scheduled action."""
        action = ScheduledAction(
            id=str(uuid4()),
            user_id=user_id,
            type=type,
            execute_at_utc=execute_at_utc,
            timezone=timezone_name,
            status=ScheduledActionStatus.PENDING,
            payload=payload,
        )
        await self._action_repo.save(action)
        return action

    async def create_once(
        self,
        *,
        request_id: str,
        user_id: str,
        type: ScheduledActionType,
        execute_at_utc: datetime,
        timezone_name: str,
        payload: dict[str, Any],
    ) -> tuple[ScheduledAction, bool]:
        """Idempotently create a PENDING scheduled action.

        The action id is derived deterministically from ``user_id`` and
        ``request_id`` via ``uuid5(NAMESPACE_URL, ...)``. The repository's
        :meth:`create_once` performs an ``INSERT ... ON CONFLICT DO NOTHING``.
        A retry with the same ``request_id`` returns the original action
        with ``created=False`` and does NOT overwrite its status or payload.

        Returns ``(action, created)``.
        """
        action_id = str(uuid5(NAMESPACE_URL, f"echo:send:{user_id}:{request_id}"))
        action = ScheduledAction(
            id=action_id,
            user_id=user_id,
            type=type,
            execute_at_utc=execute_at_utc,
            timezone=timezone_name,
            status=ScheduledActionStatus.PENDING,
            payload=payload,
        )
        return await self._action_repo.create_once(action)

    async def list_pending(self, user_id: str) -> list[ScheduledAction]:
        """List all PENDING actions for a user."""
        return await self._action_repo.list_pending(user_id)

    async def get_by_request_id(
        self, request_id: str, user_id: str
    ) -> ScheduledAction | None:
        """Check if a scheduled action already exists for this request_id."""
        action_id = str(uuid5(NAMESPACE_URL, f"echo:send:{user_id}:{request_id}"))
        return await self._action_repo.get(action_id)

    async def cancel(self, action_id: str, user_id: str) -> bool:
        """Cancel a PENDING action."""
        return await self._action_repo.cancel(action_id, user_id)

    @traceable(name="wfm.scheduling.execute")
    async def execute(self, action: ScheduledAction) -> str:
        """Execute a scheduled action.

        For ``SEND_WHATSAPP_MESSAGE``: resolves the user's WhatsApp connection,
        runs the send via ``runtime.execute(EXTERNAL_WRITE)`` with idempotency.

        For ``SEND_BOT_MESSAGE``: sends a reminder via the bot channel
        (360dialog). No idempotency needed — a duplicate bot message is
        annoying but not irreversible.

        Raises ``ValueError`` for unsupported action types.
        """
        if action.type is ScheduledActionType.SEND_WHATSAPP_MESSAGE:
            return await self._execute_whatsapp_send(action)
        if action.type is ScheduledActionType.SEND_BOT_MESSAGE:
            return await self._execute_bot_send(action)
        raise ValueError(f"unsupported action type: {action.type}")

    async def _execute_whatsapp_send(self, action: ScheduledAction) -> str:
        """Execute a provider-neutral WhatsApp message send with idempotency."""
        # Resolve the user's WhatsApp connection at execution time.
        conn = await self._connection_repo.get_by_user(action.user_id)
        if conn is None:
            error = f"no WhatsApp connection for user {action.user_id}"
            await self._action_repo.mark_failed(action.id, error)
            raise PermanentError(error)

        chat_id = action.payload.get("chat_id", "")
        message = action.payload.get("message", "")
        if not chat_id or not message:
            error = f"action {action.id} payload missing chat_id or message"
            await self._action_repo.mark_failed(action.id, error)
            raise PermanentError(error)

        send_input = _SendInput(
            connection=conn.ref,
            chat_id=chat_id,
            message=message,
        )
        idempotency_key = f"whatsapp:send:{action.user_id}:{action.id}"
        context = RunContext(operation_name="scheduled_send")

        try:
            result = await execute(
                operation=self._send_operation,
                input_=send_input,
                context=context,
                policy=EXTERNAL_WRITE,
                event_sink=self._event_sink,
                idempotency_key=idempotency_key,
                idempotency_store=self._idempotency_store,
            )
        except IndeterminateError as exc:
            await self._action_repo.mark_indeterminate(action.id, str(exc))
            raise
        except PermanentError as exc:
            await self._action_repo.mark_failed(action.id, str(exc))
            raise

        provider_message_id = result.value
        await self._action_repo.mark_succeeded(
            action.id,
            {"provider_message_id": provider_message_id},
        )
        return provider_message_id

    @traceable(
        name="wfm.scheduling.bot_send",
        client=tracing_client,
        process_inputs=safe_bot_send_inputs,
        process_outputs=safe_bot_send_output,
    )
    async def _execute_bot_send(self, action: ScheduledAction) -> str:
        """Execute a bot-channel reminder send through the runtime executor.

        Routes through :func:`echo_v2.runtime.executor.execute` with
        ``EXTERNAL_WRITE`` policy and idempotency — same guardrails as
        Green sends. A duplicate bot message is annoying, but the
        executor also provides retry, error classification, and event
        emission that we want for all external writes.

        Payload:
        * ``chat_id`` (required) — recipient phone number.
        * ``message`` (required for text) — body text.
        * ``buttons`` (optional) — list of ``{id, title}`` dicts. When
          present, sends an interactive button message instead of text.
        * ``kind`` (optional) — when ``"waiting_for_me_reminder"``, the
          ``send_validator`` is called to check whether the reminder is
          still relevant. If it returns ``False``, the send is skipped.
        """
        # Self-validation for waiting-for-me reminders (before executor).
        if (
            self._send_validator is not None
            and action.payload.get("kind") == "waiting_for_me_reminder"
        ):
            should_send = await self._send_validator(action.payload)
            if not should_send:
                _logger.info(
                    "scheduling: skipping stale reminder action %s "
                    "(active item no longer matches)",
                    action.id,
                )
                await self._action_repo.mark_succeeded(action.id, {"skipped": True})
                return "bot_skipped"

        if self._bot_channel is None:
            error = "no bot channel configured for SEND_BOT_MESSAGE"
            await self._action_repo.mark_failed(action.id, error)
            raise PermanentError(error)

        chat_id = action.payload.get("chat_id", "")
        if not chat_id:
            error = f"action {action.id} payload missing chat_id"
            await self._action_repo.mark_failed(action.id, error)
            raise PermanentError(error)

        if (
            action.payload.get("kind")
            in {
                "guard_alert",
                "guard_parent_attention",
                "guard_exposure_alert",
                "guard_newsletter_alert",
            }
            and self._guard_send_validator is not None
        ):
            allowed = await self._guard_send_validator(action.payload)
            if not allowed:
                reason = "Guard alert authorization or freshness check failed"
                await self._action_repo.mark_cancelled(action.id, reason)
                return "guard_alert_suppressed"

        # Guard feedback thank-you: WhatsApp's 24-hour customer-service
        # window is opened by the inbound quick reply that triggered this
        # action. Once that window has elapsed, sending would be rejected
        # by the provider — skip instead of failing.
        if action.payload.get("kind") == "guard_parent_feedback_thank_you":
            expires_at = _parse_expires_at(action.payload.get("expires_at"))
            if expires_at is not None and expires_at <= datetime.now(timezone.utc):
                _logger.info(
                    "scheduling: skipping expired guard feedback thank-you %s",
                    action.id,
                )
                await self._action_repo.mark_succeeded(
                    action.id,
                    {"skipped": True, "reason": "guard_feedback_window_expired"},
                )
                return "bot_skipped"

        template = action.payload.get("template")
        if template is not None:
            selected_name: str | None = None
            fallback = action.payload.get("feedback_fallback_template")
            if fallback is not None and action.payload.get("kind") in {
                "guard_parent_attention",
                "guard_exposure_alert",
                "guard_newsletter_alert",
            }:
                # Feedback-enabled v2 alert with an embedded old-template
                # fallback. Send v2 only while feedback handling (and its
                # configuration) is currently effective; otherwise roll
                # back to the old template without quick-reply buttons.
                if await self._guard_feedback_templates_active():
                    selected = template
                else:
                    selected = fallback
                selected_name = str(selected.get("name", ""))
            else:
                selected = template
            # Template send (e.g. snooze reminder). No free-text validation —
            # the template is pre-approved by WhatsApp and can be delivered
            # outside the 24-hour session window.
            send_input = _BotSendInput(
                chat_id=chat_id,
                message="",
                template=selected,
            )
            # Persist the actually-selected template name before the
            # external send so the callback handler can prove which
            # template a notification carried (crash/rollback safe).
            if selected_name is not None:
                precheck_key = str(
                    action.payload.get("idempotency_key")
                    or f"bot:send:{action.user_id}:{action.id}"
                )
                cached_outcome = await self._idempotency_store.get(precheck_key)
                if cached_outcome is not None:
                    # A prior attempt already completed this send —
                    # execute() below will replay the cached provider
                    # message ID without a new provider call. The recorded
                    # selected_template must keep describing the template
                    # the original attempt actually sent, so this attempt
                    # does not overwrite it (e.g. after a crash between
                    # send and terminal persistence, with the rollout
                    # flag since disabled).
                    pass
                elif not await self._action_repo.record_selected_template(
                    action.id, action.claimed_at, selected_name
                ):
                    # Ownership lost: the claim's claimed_at no longer
                    # matches (stale lease recovered and re-claimed by
                    # another worker) or the row is already terminal. This
                    # worker must not perform a new external send — the
                    # current owner executes it.
                    _logger.info(
                        "scheduling: stale claim on action %s; skipping send",
                        action.id,
                    )
                    return "bot_stale_claim"
                # Residual window (documented): if another worker's send
                # is IN FLIGHT (no terminal outcome yet), this attempt
                # writes its own selection and then waits on that
                # worker's outcome. If the rollout flag flipped between
                # the two claims, the recorded template can diverge from
                # the in-flight send. The divergence is always in the
                # restrictive direction: a v2 send recorded as fallback
                # can only LOSE a callback (rejected as not
                # feedback-enabled), never falsely authorize one.
        else:
            message = action.payload.get("message", "")
            buttons = action.payload.get("buttons")
            if buttons and not message:
                error = f"action {action.id} payload missing message for buttons"
                await self._action_repo.mark_failed(action.id, error)
                raise PermanentError(error)
            if not buttons and not message:
                error = f"action {action.id} payload missing message"
                await self._action_repo.mark_failed(action.id, error)
                raise PermanentError(error)
            send_input = _BotSendInput(
                chat_id=chat_id,
                message=message,
                buttons=buttons,
            )

        idempotency_key = str(
            action.payload.get("idempotency_key")
            or f"bot:send:{action.user_id}:{action.id}"
        )
        context = RunContext(operation_name="scheduled_bot_send")

        try:
            result = await execute(
                operation=self._bot_send_operation,
                input_=send_input,
                context=context,
                policy=EXTERNAL_WRITE,
                event_sink=self._event_sink,
                idempotency_key=idempotency_key,
                idempotency_store=self._idempotency_store,
            )
        except IndeterminateError as exc:
            await self._record_reconnect_delivery(
                action, "reconnect.template_indeterminate", "indeterminate"
            )
            await self._action_repo.mark_indeterminate(action.id, str(exc))
            raise
        except PermanentError as exc:
            await self._record_reconnect_delivery(
                action, "reconnect.template_failed", "failed"
            )
            await self._action_repo.mark_failed(action.id, str(exc))
            raise

        provider_message_id = result.value
        baileys_event_id = action.payload.get("baileys_event_id")
        if self._baileys_event_repo is not None and baileys_event_id:
            await self._baileys_event_repo.mark_notification_sent(str(baileys_event_id))
            await self._record_reconnect_delivery(
                action, "reconnect.template_sent", "sent"
            )
        await self._action_repo.mark_succeeded(
            action.id,
            {"sent": True, "provider_message_id": provider_message_id},
        )
        return provider_message_id or "bot_sent"

    async def _record_reconnect_delivery(
        self, action: ScheduledAction, name: str, status: str
    ) -> None:
        request_id = action.payload.get("reconnect_request_id")
        if self._baileys_event_repo is None or request_id is None:
            return
        try:
            await self._baileys_event_repo.record_reconnect_event(
                name,
                child_id=str(action.payload["reconnect_child_id"]),
                request_id=str(request_id),
                status=status,
            )
        except Exception:
            _logger.exception(
                "reconnect delivery event persistence failed action_id=%s", action.id
            )

    async def _send_operation(self, inp: _SendInput) -> str:
        """The actual send, called by ``runtime.execute``."""
        return await self._messaging.send_message(
            inp.connection,
            inp.chat_id,
            inp.message,
        )

    async def _bot_send_operation(self, inp: _BotSendInput) -> str:
        """The actual bot send, called by ``runtime.execute``.

        Three modes:
        * ``template`` set → send a pre-approved WhatsApp template (e.g.
          the snooze reminder). Can be delivered outside the 24-hour
          session window.
        * ``buttons`` set → free-text interactive button message.
        * Neither → plain free-text message.
        """
        bot = self._bot_channel
        if bot is None:
            return "bot_sent"
        if inp.template is not None:
            template_kwargs: dict[str, Any] = {}
            if inp.template.get("url_suffix") is not None:
                template_kwargs["url_suffix"] = inp.template["url_suffix"]
            if inp.template.get("quick_reply_payload") is not None:
                template_kwargs["quick_reply_payload"] = inp.template[
                    "quick_reply_payload"
                ]
            if inp.template.get("quick_reply_payloads") is not None:
                template_kwargs["quick_reply_payloads"] = inp.template[
                    "quick_reply_payloads"
                ]
            msg_id = await bot.send_template(
                inp.chat_id,
                inp.template["name"],
                inp.template["language"],
                inp.template["body_params"],
                **template_kwargs,
            )
            return msg_id or "bot_sent"
        if inp.buttons:
            msg_id = await bot.send_buttons(
                inp.chat_id,
                body_text=inp.message,
                buttons=inp.buttons,
            )
            return msg_id or "bot_sent"
        await bot.send_text(inp.chat_id, inp.message)
        return "bot_sent"


def _parse_expires_at(raw: Any) -> datetime | None:
    """Parse an ISO-8601 ``expires_at`` payload value, tolerating junk."""
    if not isinstance(raw, str) or not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)
