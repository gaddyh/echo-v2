"""Submit the Newsletter Guard templates to 360dialog.

Two templates (both required by the existing global feedback flag
convention — the scheduler sends the v2 feedback template while feedback
handling is effective and falls back to the plain template otherwise):

- ``guard_newsletter_alert_he`` — the plain (non-feedback) notification.
- ``guard_newsletter_alert_he_v2`` — the feedback-enabled template: the
  same copy plus a usefulness question with two quick-reply buttons
  (כן / לא; button labels are plain text — Meta rejects emoji buttons).

At send time Echo supplies a dynamic payload per button so each response
can be traced back to the exact durable scheduled notification action:

    guard:feedback:<scheduled_action_id>:yes
    guard:feedback:<scheduled_action_id>:no

The copy is interaction-neutral by construction: it states only that the
channel published content requiring attention — it never claims the child
read, opened, saw, or interacted with it (the analyzer prompt
contractually forbids interaction claims in the summary slot as well).

Usage:
    .venv/bin/python scripts/create_guard_newsletter_alert_template.py
        Submit both Newsletter templates to 360dialog (reads D360_API_KEY
        and D360_API_BASE_URL from .env; the API key is never printed).
    .venv/bin/python scripts/create_guard_newsletter_alert_template.py --print-only
        Print the exact creation payloads as JSON without any network call.
    .venv/bin/python scripts/create_guard_newsletter_alert_template.py --template <name>
        Submit only one template.

``allow_category_change`` is ``false`` so a Meta reclassification surfaces
as a rejection for product review rather than silently accepted. Template
approval by Meta is still required before enabling
``GUARD_NEWSLETTER_ANALYZER_ENABLED``. Existing Security and Exposure
templates are never modified or resubmitted by this script.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys

from dotenv import load_dotenv

TEMPLATE_CATEGORY = "UTILITY"
TEMPLATE_LANGUAGE = "he"
NEWSLETTER_TEMPLATE_NAME = "guard_newsletter_alert_he"
NEWSLETTER_TEMPLATE_NAME_V2 = "guard_newsletter_alert_he_v2"
FEEDBACK_QUESTION = "האם ההתראה הייתה מועילה לך?"
FEEDBACK_YES_BUTTON = "כן"
FEEDBACK_NO_BUTTON = "לא"

_HEADER = "עדכון על תוכן בערוץ"
# Meta rejects templates whose body ends with a variable (subcode
# 2388299) — the plain fallback closes with the interaction-neutral
# disclaimer; the v2 template closes with the feedback question.
_BODY = (
    "📺 בערוץ וואטסאפ ש{{1}} עוקב אחריו פורסם תוכן הדורש תשומת לב.\n\n{{2}}\n\n"
    "אין אינדיקציה שהילד/ה נחשף לתוכן או פתח אותו."
)
_EXAMPLE = ["שי", "ערוץ הכדורגל: פורסם קישור לערוץ תוכן למבוגרים בלבד."]

__all__ = [
    "FEEDBACK_NO_BUTTON",
    "FEEDBACK_QUESTION",
    "FEEDBACK_YES_BUTTON",
    "NEWSLETTER_TEMPLATE_NAME",
    "NEWSLETTER_TEMPLATE_NAME_V2",
    "template_payload",
    "template_payloads",
]


def template_payload(
    template_name: str = NEWSLETTER_TEMPLATE_NAME,
) -> dict[str, object]:
    """Build the creation payload for one Newsletter alert template."""
    if template_name == NEWSLETTER_TEMPLATE_NAME_V2:
        body = f"{_BODY}\n\n{FEEDBACK_QUESTION}"
    elif template_name == NEWSLETTER_TEMPLATE_NAME:
        body = _BODY
    else:
        raise ValueError(f"unsupported template: {template_name}")
    components: list[dict[str, object]] = [
        {"type": "HEADER", "format": "TEXT", "text": _HEADER},
        {
            "type": "BODY",
            "text": body,
            "example": {"body_text": [_EXAMPLE]},
        },
        {"type": "FOOTER", "text": "Echo Guard"},
    ]
    if template_name == NEWSLETTER_TEMPLATE_NAME_V2:
        components.append(
            {
                "type": "BUTTONS",
                "buttons": [
                    {"type": "QUICK_REPLY", "text": FEEDBACK_YES_BUTTON},
                    {"type": "QUICK_REPLY", "text": FEEDBACK_NO_BUTTON},
                ],
            }
        )
    return {
        "name": template_name,
        "category": TEMPLATE_CATEGORY,
        "language": TEMPLATE_LANGUAGE,
        # Do not allow Meta to silently reclassify (e.g. to MARKETING) —
        # a category change must surface as a rejection for product review.
        "allow_category_change": False,
        "components": components,
    }


def template_payloads() -> tuple[dict[str, object], dict[str, object]]:
    return (
        template_payload(NEWSLETTER_TEMPLATE_NAME),
        template_payload(NEWSLETTER_TEMPLATE_NAME_V2),
    )


async def _submit(api_base_url: str, api_key: str, payload: dict[str, object]) -> None:
    import httpx

    url = f"{api_base_url}/message_templates"
    headers = {"D360-API-KEY": api_key, "Content-Type": "application/json"}
    name = payload["name"]
    print(f"Submitting template '{name}' to 360dialog...")
    print(f"  URL: {url}")
    print(f"  Category: {TEMPLATE_CATEGORY} (allow_category_change=False)")
    print(f"  Language: {TEMPLATE_LANGUAGE}")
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
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--print-only",
        action="store_true",
        help="Print the creation payloads as JSON without any network call",
    )
    parser.add_argument(
        "--template",
        choices=[NEWSLETTER_TEMPLATE_NAME, NEWSLETTER_TEMPLATE_NAME_V2],
        help="Submit only one template (default: both)",
    )
    args = parser.parse_args()

    import os

    if args.print_only:
        payloads = (
            (template_payload(args.template),) if args.template else template_payloads()
        )
        for payload in payloads:
            print(json.dumps(payload, indent=2, ensure_ascii=False))
        return

    load_dotenv()
    api_key = os.environ.get("D360_API_KEY", "")
    if not api_key:
        print("ERROR: D360_API_KEY is not set. Add it to .env or export it.")
        sys.exit(1)
    api_base_url = os.environ.get(
        "D360_API_BASE_URL", "https://waba-v2.360dialog.io"
    ).rstrip("/")
    payloads = (
        (template_payload(args.template),) if args.template else template_payloads()
    )
    for payload in payloads:
        await _submit(api_base_url, api_key, payload)
    print(
        "\nSubmitted. Check approval status in the 360dialog dashboard "
        "(Meta review is required before enabling "
        "GUARD_NEWSLETTER_ANALYZER_ENABLED)."
    )


if __name__ == "__main__":
    asyncio.run(main())
