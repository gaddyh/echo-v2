"""Deterministic scheduled-action identity and Guard feedback payload grammar.

The scheduled-action UUID is the durable notification identity Echo already
uses everywhere (``SchedulingService.create_once``, the Exposure delivery
reservation, and the Incident Tracker). This module exposes the exact same
formula so Phase 1 parent feedback can embed it into template quick-reply
buttons without introducing a new identifier or changing scheduling
idempotency semantics.
"""

from __future__ import annotations

import re
from uuid import NAMESPACE_URL, UUID, uuid5

__all__ = [
    "build_fallback_template",
    "build_feedback_template",
    "guard_feedback_button_payloads",
    "parse_guard_feedback_payload",
    "scheduled_action_id",
    "trim_exposure_summary",
]

_FEEDBACK_PREFIX = "guard:feedback"
_FEEDBACK_PATTERN = re.compile(
    r"^guard:feedback:(?P<action_id>[0-9a-fA-F-]{36}):(?P<answer>yes|no)$"
)


def scheduled_action_id(user_id: str, request_id: str) -> str:
    """The deterministic scheduled-action UUID (uuid5) for a send request.

    Identical to ``SchedulingService.create_once`` and the Incident Tracker's
    action builder — the single source of durable notification identity.
    """
    return str(uuid5(NAMESPACE_URL, f"echo:send:{user_id}:{request_id}"))


def guard_feedback_button_payloads(action_id: str) -> list[str]:
    """The two dynamic quick-reply payloads for one notification action."""
    return [
        f"{_FEEDBACK_PREFIX}:{action_id}:yes",
        f"{_FEEDBACK_PREFIX}:{action_id}:no",
    ]


def is_guard_feedback_payload(payload: str | None) -> bool:
    """True when the button payload is in the Guard feedback namespace.

    Matches malformed payloads too — the namespace prefix alone routes the
    event to the dedicated Guard feedback handler so it can never leak into
    unrelated generic handlers.
    """
    return payload is not None and payload.startswith(f"{_FEEDBACK_PREFIX}:")


def parse_guard_feedback_payload(payload: str | None) -> tuple[UUID, bool] | None:
    """Strictly parse ``guard:feedback:<scheduled_action_id>:yes|no``.

    Returns ``(action_id, helpful)`` or ``None`` for any malformed payload.
    Only a canonical UUID string and the exact ``yes``/``no`` answers are
    accepted; anything else is consumed as malformed by the handler.
    """
    if not payload:
        return None
    match = _FEEDBACK_PATTERN.match(payload)
    if match is None:
        return None
    try:
        action_id = UUID(match.group("action_id"))
    except ValueError:
        return None
    # Only the canonical lowercase form is accepted — payloads are always
    # embedded lowercase and echoed verbatim by the provider, so anything
    # else is not a callback from one of our buttons.
    if str(action_id) != match.group("action_id"):
        return None
    return action_id, match.group("answer") == "yes"


def build_feedback_template(
    *,
    template_name: str,
    language: str,
    body_params: list[str],
    action_id: str,
) -> dict[str, object]:
    """The v2 feedback-enabled template block for a scheduled action payload.

    Carries the two dynamic quick-reply payloads keyed to the durable
    notification action ID.
    """
    return {
        "name": template_name,
        "language": language,
        "body_params": body_params,
        "quick_reply_payloads": guard_feedback_button_payloads(action_id),
    }


def build_fallback_template(
    *,
    template_name: str,
    language: str,
    body_params: list[str],
) -> dict[str, object]:
    """The old (non-feedback) template block stored as a v2 action's fallback.

    The scheduler sends this instead of v2 whenever feedback handling is
    disabled or its configuration is invalid at execution time.
    """
    return {
        "name": template_name,
        "language": language,
        "body_params": body_params,
    }


def trim_exposure_summary(summary: str) -> str:
    """Remove one trailing period from an Exposure summary.

    The approved Exposure template body renders ``{{2}}.`` — a summary that
    already ends in a period would render ``..``. Trimming exactly one
    terminal period keeps a single final period while preserving the
    template copy. No other whitespace or punctuation is touched.
    """
    if summary.endswith("."):
        return summary[:-1]
    return summary
