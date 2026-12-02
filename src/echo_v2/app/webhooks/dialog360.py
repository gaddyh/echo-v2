"""360dialog webhook ingress route for the Echo Business Bot.

Static endpoint::

    POST /webhooks/bot/dialog360

Auth: a shared bearer secret (``D360_WEBHOOK_SECRET``). 360dialog sends
it back in the ``Authorization`` header as ``Bearer <secret>``. We
compare with ``hmac.compare_digest`` to avoid timing attacks. A non-empty
secret is required at build time — the server refuses to start without it.

Idempotency: the route uses a :class:`WebhookInbox` to track the processing
lifecycle per ``event.event_id`` (the WhatsApp message ID ``wamid.*``).
360dialog retries webhooks; the inbox ensures a mid-processing crash
doesn't turn a retry into a lost duplicate: ``claim`` → process →
``succeed``/``fail``. A ``failed`` event is re-claimable on the next retry.

The route does **only** ingress + auth + inbox + dispatch to the
:class:`SchedulingFlowService`. No business logic here.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
from typing import Any

from fastapi import APIRouter, Header, HTTPException, Request
from langsmith import traceable

from echo_v2.app.webhooks.inbox import InMemoryWebhookInbox, WebhookInbox
from echo_v2.integrations.dialog360.events import Dialog360EventAdapter
from echo_v2.observability.privacy import correlation_id
from echo_v2.observability.sanitizers import (
    safe_webhook_inputs,
    safe_webhook_output,
)
from echo_v2.observability.tracing import tracing_client
from echo_v2.ports.bot import BotEvent, BotEventAdapter, BotEventType
from echo_v2.services.guard_feedback_ids import is_guard_feedback_payload
from echo_v2.services.scheduling_flow import SchedulingFlowService

__all__ = ["build_router"]

_logger = logging.getLogger("echo_v2.app.webhooks.dialog360")


def _safe_correlation_id(value: str) -> str:
    try:
        return correlation_id(value)
    except RuntimeError:
        return "unavailable"


def build_router(
    *,
    flow_service: SchedulingFlowService,
    webhook_secret: str,
    adapter: BotEventAdapter | None = None,
    inbox: WebhookInbox | None = None,
    onboarding_service: Any | None = None,
    feedback_handler: Any | None = None,
    command_router: Any | None = None,
    guard_parent_feedback_handler: Any | None = None,
) -> APIRouter:
    """Build a 360dialog bot webhook router.

    Args:
        flow_service: The scheduling flow service. Used as the fallback
            handler when no command and no active flow matched, and as
            the scheduling flow in the flow registry.
        webhook_secret: The bearer secret expected in the Authorization header.
            Required — the router refuses to build without it.
        adapter: Event adapter (defaults to :class:`Dialog360EventAdapter`).
        inbox: Persistent webhook inbox (defaults to in-memory). Tracks
            processing/processed/failed so a mid-processing crash doesn't
            lose a provider retry.
        onboarding_service: Optional :class:`OnboardingService`. If set,
            unknown users are routed to onboarding instead of being rejected.
            Also handles the name-collection step after connection.
        feedback_handler: Optional :class:`FeedbackHandler`. Handles the
            feedback flyloop: template button taps, list item selections,
            feedback button callbacks, and miss reports.
        command_router: Optional :class:`BotCommandRouter`. If set, the
            webhook uses it for explicit command dispatch instead of the
            legacy pre-handler chain. The legacy chain is kept as a
            fallback for backward compatibility.
        guard_parent_feedback_handler: Optional
            :class:`GuardParentFeedbackHandler`. Dispatched first for the
            strict ``guard:feedback:`` quick-reply namespace (valid and
            malformed payloads alike) so Guard feedback callbacks never
            reach WaitingForMe feedback, onboarding, commands, or the
            generic fallback.
    """
    if not webhook_secret:
        raise ValueError(
            "D360_WEBHOOK_SECRET must be set — the webhook refuses to start "
            "without a shared secret. Without it anyone can call the endpoint."
        )

    router = APIRouter()
    parse_adapter = adapter or Dialog360EventAdapter()
    inbox_store = inbox or InMemoryWebhookInbox()
    secret_hash = hashlib.sha256(webhook_secret.encode("utf-8")).digest()

    async def _dispatch(event: BotEvent) -> None:
        """Route the event to the appropriate handler."""
        # Guard parent feedback: strict namespace interception first, so
        # recognized-but-invalid payloads never leak into unrelated
        # handlers (WaitingForMe, onboarding, commands, generic fallback).
        if _is_guard_feedback_event(event) and (
            guard_parent_feedback_handler is not None
        ):
            await guard_parent_feedback_handler.handle(event)
            return

        # New path: explicit command router.
        if command_router is not None:
            await command_router.route(event)
            return

        # Legacy path: pre-handler chain (kept for backward compatibility).
        # Pre-handler: feedback flyloop (template button, list, feedback buttons).
        if feedback_handler is not None:
            handled = await feedback_handler.handle(event)
            if handled:
                return

        # Onboarding pre-handler: if the user is unknown or in onboarding,
        # route to the onboarding service instead of the flow service.
        if onboarding_service is not None:
            # Check 'קוד' (exact match) first for ANY known user — before
            # handle_name_response (which would eat it as a name) and before
            # the flow service (so active/failed users can re-pair too).
            if (
                event.type is BotEventType.TEXT
                and event.text
                and event.text.strip() == "קוד"
            ):
                handled = await onboarding_service.handle_resend_request(
                    event.user_phone
                )
                if handled:
                    return

            handle_parent_event = getattr(
                onboarding_service, "handle_parent_event", None
            )
            if handle_parent_event is not None and await handle_parent_event(event):
                return

            is_onboarding = await onboarding_service.is_onboarding(event.user_phone)
            if is_onboarding:
                # Handle name response (after connection).
                if event.type is BotEventType.TEXT and event.text:
                    handled = await onboarding_service.handle_name_response(
                        event.user_phone, event.text
                    )
                    if handled:
                        return
                return

            # Check if user is fully unknown — consent-first onboarding.
            user_info = await flow_service._user_resolver.resolve(event.user_phone)
            if user_info is None:
                await onboarding_service.handle_unknown_event(event)
                return

        # Dispatch to the flow service.
        await flow_service.handle(event)

    async def _handle_webhook(
        request: Request,
        authorization: str | None,
    ) -> dict[str, str]:
        try:
            payload = await request.json()
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="invalid json") from exc
        if not isinstance(payload, dict):
            raise HTTPException(status_code=400, detail="invalid payload")

        # Auth: bearer token. 360dialog sends the secret back in the
        # ``Authorization`` header as ``Bearer <secret>``. We compare with
        # ``hmac.compare_digest`` to avoid timing attacks. A non-empty secret
        # is required at build time, so auth is always enforced.
        if not _valid_bearer(authorization, secret_hash):
            raise HTTPException(status_code=401, detail="unauthorized")

        # Parse the webhook into a canonical BotEvent.
        event = parse_adapter.parse(payload)
        if event is None:
            _logger.info("dialog360 webhook ignored payload")
            return {"status": "ignored"}

        _logger.info(
            "dialog360 webhook parsed event_id=%s type=%s phone_hash=%s",
            event.event_id,
            event.type.value,
            _safe_correlation_id(event.user_phone),
        )

        # Claim the event in the persistent inbox. Returns False if already
        # processed (true duplicate) or currently processing.
        if not await inbox_store.claim(event.event_id):
            # Narrow Guard-feedback recovery: the inbox claim and the
            # feedback UoW are not one transaction, so a crash between
            # claim and commit can leave the row `processing` while the
            # provider retries. The handler is fully idempotent (unique
            # inbound message ID, deterministic thank-you action), so it
            # is safe to re-run here. On success we transition the row to
            # `processed` (the conditional update only fires from
            # `processing`); on failure we do NOT call ``fail`` — this
            # request does not own the claim and must not overwrite
            # another request's inbox state. Provider retries re-enter.
            if _is_guard_feedback_event(event) and (
                guard_parent_feedback_handler is not None
            ):
                _logger.info(
                    "dialog360 guard feedback duplicate-claim reprocess type=%s",
                    event.type.value,
                )
                try:
                    await guard_parent_feedback_handler.handle(event)
                except Exception:
                    # Do NOT call fail() — this request does not own the
                    # inbox claim and must not overwrite another owner's
                    # state. A retryable non-2xx response keeps the
                    # provider retrying until a claim owner or a later
                    # duplicate reprocess succeeds; acknowledging with
                    # 200 here could permanently lose the feedback after a
                    # crash plus a transient database failure.
                    _logger.exception(
                        "guard feedback duplicate reprocess failed for %s",
                        event.event_id,
                    )
                    raise HTTPException(
                        status_code=503,
                        detail="guard feedback reprocessing failed",
                    )
                await inbox_store.succeed(event.event_id)
                return {"status": "received"}
            _logger.info("dialog360 webhook duplicate event type=%s", event.type.value)
            return {"status": "duplicate"}

        # Process the event. On success → mark processed (terminal). On
        # failure → mark failed (re-claimable on the next provider retry).
        try:
            await _dispatch(event)
        except Exception:
            _logger.exception("webhook dispatch failed for event %s", event.event_id)
            await inbox_store.fail(event.event_id, "dispatch exception")
            raise
        else:
            await inbox_store.succeed(event.event_id)
            _logger.info(
                "dialog360 webhook completed type=%s phone_hash=%s",
                event.type.value,
                _safe_correlation_id(event.user_phone),
            )

        return {"status": "received"}

    @router.post("/webhooks/bot/dialog360")
    @traceable(
        name="wfm.webhook.dialog360",
        client=tracing_client,
        process_inputs=safe_webhook_inputs,
        process_outputs=safe_webhook_output,
    )
    async def dialog360_webhook(
        request: Request,
        authorization: str | None = Header(default=None),
    ) -> dict[str, str]:
        return await _handle_webhook(request, authorization)

    @router.post("/webhook/360dialog")
    @traceable(
        name="wfm.webhook.dialog360",
        client=tracing_client,
        process_inputs=safe_webhook_inputs,
        process_outputs=safe_webhook_output,
    )
    async def dialog360_webhook_alt(
        request: Request,
        authorization: str | None = Header(default=None),
    ) -> dict[str, str]:
        return await _handle_webhook(request, authorization)

    return router


def _is_guard_feedback_event(event: BotEvent) -> bool:
    """True when the event is in the Guard feedback button namespace."""
    return event.type is BotEventType.BUTTON_REPLY and is_guard_feedback_payload(
        event.button_payload or event.button_id
    )


def _valid_bearer(authorization: str | None, expected_hash: bytes) -> bool:
    """Constant-time validation of a bearer token against the hash.

    Accepts both ``Bearer <token>`` and a bare ``<token>`` — 360dialog sends
    exactly the value you configure in the dashboard, so if you set the
    header value to just the secret (without ``Bearer `` prefix), that's
    what arrives.
    """
    if not authorization:
        return False
    parts = authorization.split(" ", 1)
    if len(parts) == 2 and parts[0].lower() == "bearer":
        candidate = parts[1].strip()
    else:
        candidate = authorization.strip()
    candidate_hash = hashlib.sha256(candidate.encode("utf-8")).digest()
    return hmac.compare_digest(candidate_hash, expected_hash)
