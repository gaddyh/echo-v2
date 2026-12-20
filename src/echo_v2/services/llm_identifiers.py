"""Request-local short message identifiers for Guard judge LLM payloads.

Long message UUIDs are difficult for judge models to reproduce exactly:
the PR1 gate-7 investigation showed the Security judge scrambling UUID
middle segments when citing evidence, and the targeted PoC showed that
short positional identifiers eliminate the failure (0/54 invalid
citations vs 37/54 with UUIDs; PR #181 and issue #180). This module
translates the message identifiers in a serialized analyzer input to
short, deterministic positional IDs (``M1``..``Mn`` over the input's own
chronological message array) and back, strictly at the LLM request
boundary:

- The mapping is derived from the request's own message array —
  deterministic and request-local, with no shared state.
- Append-stable: adding a message appends ``M{n+1}`` and leaves
  ``M1..Mn`` (and the serialized prefix) unchanged, so provider prompt
  caches keyed on the request prefix keep working.
- Idempotent: inputs whose message IDs are already short positional IDs
  translate to themselves.
- Original IDs are preserved in every persisted record and domain
  object: only the bytes sent to the LLM use the short form, and model
  citations are reverse-mapped before anything is persisted.
- Evidence identifiers that are intentionally absent from the input
  (corruption variants, analyzer bugs) translate to deterministic
  distinct short IDs beyond the input's range and therefore remain
  invalid under strict membership validation — no fuzzy matching.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

__all__ = [
    "IdentifierView",
    "restore_ids",
    "short_id_view",
    "translate_analyzer_output",
]


@dataclass(frozen=True)
class IdentifierView:
    """The request-local identifier mapping for one judge request."""

    translated_input: str
    forward: dict[str, str]
    reverse: dict[str, str]


def _short_id(position: int) -> str:
    return f"M{position}"


def _message_sections(payload: object) -> list[list[dict[str, Any]]] | None:
    """Return the payload's message arrays (one or two sections).

    Legacy analyzer inputs carry a single ``messages`` array; Universal
    inputs carry ``previous_messages`` + ``latest_messages``. Returns ``None``
    when neither shape is present or a section is not a list.
    """
    if not isinstance(payload, dict):
        return None
    if isinstance(payload.get("messages"), list):
        return [payload["messages"]]
    previous = payload.get("previous_messages")
    latest = payload.get("latest_messages")
    if isinstance(previous, list) and isinstance(latest, list):
        return [previous, latest]
    return None


def short_id_view(serialized_input: str) -> IdentifierView:
    """Translate message IDs in a serialized analyzer input to short IDs.

    Returns an :class:`IdentifierView` with the translated input (the
    original JSON with each message ``id`` replaced by its positional
    ``M{i+1}`` over the combined chronological sections — a single
    ``messages`` array for legacy inputs, ``previous_messages`` +
    ``latest_messages`` for Universal inputs) and the forward/reverse maps.
    Malformed payloads pass through unchanged with empty maps — the
    downstream evidence validation remains the enforcer.
    """
    try:
        payload = json.loads(serialized_input)
    except (json.JSONDecodeError, TypeError):
        return IdentifierView(serialized_input, {}, {})
    sections = _message_sections(payload)
    if sections is None or not all(
        isinstance(message, dict)
        and isinstance(message.get("id"), str)
        and message["id"]
        for section in sections
        for message in section
    ):
        return IdentifierView(serialized_input, {}, {})
    # Fail closed on duplicate or malformed message IDs: pass the input
    # through untranslated so the judge sees exactly what it was given
    # and the strict evidence validation remains the sole authority.
    # Duplicate IDs would give one short ID to multiple message
    # positions — never silently translate ambiguous input.
    ids = [message["id"] for section in sections for message in section]
    if len(set(ids)) != len(ids):
        return IdentifierView(serialized_input, {}, {})

    forward: dict[str, str] = {}
    for position, message in enumerate(
        (message for section in sections for message in section), start=1
    ):
        original = str(message["id"])
        if original not in forward:
            forward[original] = _short_id(position)
    reverse = {short: original for original, short in forward.items()}

    translated = dict(payload)
    translated_sections = [
        [{**message, "id": forward[str(message["id"])]} for message in section]
        for section in sections
    ]
    if len(translated_sections) == 1:
        translated["messages"] = translated_sections[0]
    else:
        translated["previous_messages"] = translated_sections[0]
        translated["latest_messages"] = translated_sections[1]
    return IdentifierView(
        translated_input=json.dumps(
            translated, ensure_ascii=False, separators=(",", ":")
        ),
        forward=forward,
        reverse=reverse,
    )


def translate_analyzer_output(
    analyzer_output: dict[str, Any], view: IdentifierView
) -> dict[str, Any]:
    """Translate the analyzer output's evidence IDs into the short view.

    IDs present in the input map through the forward map; IDs absent
    from the input (intentionally invalid evidence, analyzer bugs) map to
    deterministic distinct short IDs beyond the input's message range so
    they remain strictly invalid. All other fields are copied verbatim.
    """
    evidence = analyzer_output.get("evidence_message_ids")
    if not isinstance(evidence, list) or not view.forward:
        return analyzer_output
    message_count = len(view.reverse)
    unknown: dict[str, str] = {}
    translated_ids = []
    for item in evidence:
        value = str(item)
        if value in view.forward:
            translated_ids.append(view.forward[value])
            continue
        if value not in unknown:
            message_count += 1
            unknown[value] = _short_id(message_count)
        translated_ids.append(unknown[value])
    translated = dict(analyzer_output)
    translated["evidence_message_ids"] = translated_ids
    return translated


def restore_ids(ids: list[str], view: IdentifierView) -> list[str]:
    """Reverse-map short citations back to the original message IDs.

    Unknown IDs pass through unchanged (strict membership validation
    has already rejected them before any persistence).
    """
    return [view.reverse.get(str(item), str(item)) for item in ids]
