"""Return the exact serialized user input used by a production Guard analyzer."""

from __future__ import annotations

from typing import Literal

from echo_v2.domain.guard_simple import SimpleConversation


def serialize_production_input(
    conversation: SimpleConversation, *, guard_type: Literal["security", "exposure"]
) -> str:
    if guard_type == "security":
        from echo_v2.services.guard_simple_analyzer import _build_user_message
    else:
        from echo_v2.services.guard_exposure_analyzer import _build_user_message

    return _build_user_message(conversation)
