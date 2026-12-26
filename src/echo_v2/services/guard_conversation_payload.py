"""Shared conversation serialization contract for the production Guard analyzers."""

from __future__ import annotations

from typing import Any, Literal

from echo_v2.domain.guard_simple import SimpleConversation

__all__ = ["build_conversation_payload", "serialize_production_input"]


def build_conversation_payload(
    conversation: SimpleConversation, *, include_enrichment_status: bool = False
) -> dict[str, Any]:
    """Build the shared analyzer-facing conversation representation.

    Produces the stable ``context`` — the monitored child's configured name
    when available (omitted when missing), chat type, timezone — followed by
    the chronological ``messages``: participant display names (or
    pseudonymous fallback labels) as senders, with ``is_monitored_child``
    present only on the monitored child's messages. Internal user IDs and
    chat JIDs are never serialized. ``@bot`` chats (WhatsApp's
    AI-assistant namespace, e.g. Meta AI) additionally carry
    ``chat_counterpart: "ai_assistant"`` — the structural distinction an
    analyzer needs so an AI assistant is never treated as an unknown human
    adult merely because it is not a saved contact; every other chat type
    serializes byte-identically to before (the key is absent). The
    volatile ``window`` block is appended by each analyzer after the
    messages so the reusable prompt prefix (context + messages) stays
    stable for incremental prompt caching; the Exposure analyzer
    additionally sets ``include_enrichment_status`` for its per-message
    media field.
    """
    context: dict[str, Any] = {}
    if conversation.child_name.strip():
        context["monitored_child"] = conversation.child_name
    context["chat_type"] = conversation.chat_type
    context["timezone"] = conversation.timezone
    if conversation.chat_id.endswith("@bot"):
        context["chat_counterpart"] = "ai_assistant"
    messages: list[dict[str, Any]] = []
    for message in conversation.messages:
        entry: dict[str, Any] = {"id": message.id, "sender": message.sender}
        if message.is_monitored_child:
            entry["is_monitored_child"] = True
        entry["text"] = message.text
        if include_enrichment_status:
            entry["enrichment_status"] = message.enrichment_status
        messages.append(entry)
    return {"context": context, "messages": messages}


def serialize_production_input(
    conversation: SimpleConversation,
    *,
    guard_type: Literal["security", "exposure", "newsletter"],
) -> str:
    if guard_type == "security":
        from echo_v2.services.guard_simple_analyzer import _build_user_message
    elif guard_type == "newsletter":
        from echo_v2.services.guard_newsletter_analyzer import _build_user_message
    else:
        from echo_v2.services.guard_exposure_analyzer import _build_user_message

    return _build_user_message(conversation)
