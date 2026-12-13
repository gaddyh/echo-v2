"""Submit the Newsletter Guard template to 360dialog.

The newsletter notification copy is interaction-neutral by construction:
it describes concerning content published in a channel the child follows
and never states or implies that the child read, opened, saw, or
interacted with it. ``{{1}}`` is the child name, ``{{2}}`` the analyzer
summary (channel name prefixed by the Incident Tracker) — the analyzer
prompt contractually forbids interaction claims in that slot.

Safety class: external API costs + user-visible side effects (creates a
template pending WhatsApp approval). Never run against production without
explicit approval.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys

from dotenv import load_dotenv

TEMPLATE_CATEGORY = "UTILITY"
TEMPLATE_LANGUAGE = "he"
NEWSLETTER_TEMPLATE_NAME = "guard_newsletter_alert_he"

_HEADER = "עדכון על תוכן בערוץ"
_BODY = (
    "📺 בערוץ וואטסאפ ש{{1}} עוקב אחריו פורסם תוכן שדורש תשומת לב.\n\n"
    "{{2}}\n\n"
    "שימו לב: זוהי התראה על תוכן שפורסם בערוץ — אין אינדיקציה "
    "שהילד/ה נחשף לתוכן או פתח אותו."
)
_EXAMPLE = ["שי", "ערוץ הכדורגל: פורסם קישור לערוץ תוכן למבוגרים בלבד."]


def template_payload() -> dict[str, object]:
    return {
        "name": NEWSLETTER_TEMPLATE_NAME,
        "category": TEMPLATE_CATEGORY,
        "language": TEMPLATE_LANGUAGE,
        "allow_category_change": True,
        "components": [
            {"type": "HEADER", "format": "TEXT", "text": _HEADER},
            {
                "type": "BODY",
                "text": _BODY,
                "example": {"body_text": [_EXAMPLE]},
            },
            {"type": "FOOTER", "text": "Echo Guard"},
        ],
    }


async def _submit(api_base_url: str, api_key: str, payload: dict[str, object]) -> None:
    import httpx

    url = f"{api_base_url}/message_templates"
    headers = {"D360-API-KEY": api_key, "Content-Type": "application/json"}
    name = payload["name"]
    print(f"Submitting template '{name}' to 360dialog...")
    async with httpx.AsyncClient(timeout=httpx.Timeout(30.0, connect=10.0)) as client:
        response = await client.post(url, json=payload, headers=headers)
    print(f"HTTP {response.status_code}")
    try:
        print(json.dumps(response.json(), indent=2, ensure_ascii=False))
    except ValueError:
        print(response.text)
    if response.status_code not in (200, 201):
        raise RuntimeError(f"submission failed for {name}: HTTP {response.status_code}")


async def main() -> None:
    load_dotenv()
    api_key = os.environ.get("D360_API_KEY", "")
    if not api_key:
        print("ERROR: D360_API_KEY is not set. Add it to .env or export it.")
        sys.exit(1)
    api_base_url = os.environ.get(
        "D360_API_BASE_URL", "https://waba-v2.360dialog.io"
    ).rstrip("/")
    await _submit(api_base_url, api_key, template_payload())


if __name__ == "__main__":
    asyncio.run(main())
