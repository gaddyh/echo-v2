"""Submit the Phase 1 feedback-enabled Guard templates (v2) to 360dialog.

The v2 templates preserve the approved Baseline B Security and Exposure
headers, body wording, examples, language (``he``) and footer, and append a
usefulness question with two quick-reply buttons:

    האם ההתראה הייתה מועילה לך?
    כן
    לא

(Button labels are plain text: Meta rejects template buttons containing
emojis — verified via a live submission attempt with 👍/👎 labels that was
rejected with OAuthException subcode 2388060.)

At send time Echo supplies a dynamic payload per button so each response can
be traced back to the exact durable scheduled notification action:

    guard:feedback:<scheduled_action_id>:yes
    guard:feedback:<scheduled_action_id>:no

Usage:
    .venv/bin/python scripts/create_guard_parent_attention_feedback_templates.py
        Submit both v2 templates to 360dialog (reads D360_API_KEY and
        D360_API_BASE_URL from .env; the API key is never printed).
    .venv/bin/python scripts/create_guard_parent_attention_feedback_templates.py --print-only
        Print the exact creation payloads as JSON without any network call.

Before submitting, verify the approved v1 templates in the 360dialog/Meta
dashboard still match ``scripts/create_guard_parent_attention_template.py``
(same header/body/footer/category). ``allow_category_change`` is ``false`` so
a Meta reclassification surfaces as a rejection for product review rather
than silently accepted. Template approval by Meta is still required before
enabling ``GUARD_FEEDBACK_TEMPLATE_ENABLED``.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys

from dotenv import load_dotenv

TEMPLATE_CATEGORY = "UTILITY"
TEMPLATE_LANGUAGE = "he"
SECURITY_TEMPLATE_NAME = "guard_security_alert_he_v2"
EXPOSURE_TEMPLATE_NAME = "guard_exposure_alert_he_v2"
FEEDBACK_QUESTION = "האם ההתראה הייתה מועילה לך?"
FEEDBACK_YES_BUTTON = "כן"
FEEDBACK_NO_BUTTON = "לא"

SECURITY_TEMPLATE_NAME_V1 = "guard_security_alert_he"
EXPOSURE_TEMPLATE_NAME_V1 = "guard_exposure_alert_he"

__all__ = [
    "EXPOSURE_TEMPLATE_NAME",
    "EXPOSURE_TEMPLATE_NAME_V1",
    "FEEDBACK_NO_BUTTON",
    "FEEDBACK_QUESTION",
    "FEEDBACK_YES_BUTTON",
    "SECURITY_TEMPLATE_NAME",
    "SECURITY_TEMPLATE_NAME_V1",
    "template_payload",
    "template_payloads",
]


def _v1_bodies() -> dict[str, tuple[str, str, list[str]]]:
    """The approved v1 (header, body, example) pairs, unchanged."""
    return {
        SECURITY_TEMPLATE_NAME_V1: (
            "התראת בטיחות אישית",
            ("🚨 זוהה חשש לפגיעה ב{{1}}.\n\n{{2}}\n\nמומלץ לשוחח עם הילד/ה בהקדם."),
            ["שי", "בקבוצה זוהו הודעות הכוללות איומים המופנים אליו."],
        ),
        EXPOSURE_TEMPLATE_NAME_V1: (
            "עדכון על סביבת הקבוצה",
            (
                "👀 בקבוצת הוואטסאפ של {{1}} זוהתה התנהגות פוגענית.\n\n"
                "{{2}}.\n\n"
                "כדאי להיות מודעים לשיח בקבוצות."
            ),
            ["הכיתה שלנו", "זוהתה השפלה חוזרת של אחד המשתתפים."],
        ),
    }


def template_payload(template_name: str = SECURITY_TEMPLATE_NAME) -> dict[str, object]:
    """Build the v2 creation payload for one Guard alert template."""
    if template_name == SECURITY_TEMPLATE_NAME:
        v1_name = SECURITY_TEMPLATE_NAME_V1
    elif template_name == EXPOSURE_TEMPLATE_NAME:
        v1_name = EXPOSURE_TEMPLATE_NAME_V1
    else:
        raise ValueError(f"unsupported template: {template_name}")

    header, body, example = _v1_bodies()[v1_name]
    v2_body = f"{body}\n\n{FEEDBACK_QUESTION}"
    return {
        "name": template_name,
        "category": TEMPLATE_CATEGORY,
        "language": TEMPLATE_LANGUAGE,
        # Do not allow Meta to silently reclassify (e.g. to MARKETING) —
        # a category change must surface as a rejection for product review.
        "allow_category_change": False,
        "components": [
            {"type": "HEADER", "format": "TEXT", "text": header},
            {
                "type": "BODY",
                "text": v2_body,
                "example": {"body_text": [example]},
            },
            {"type": "FOOTER", "text": "Echo Guard"},
            {
                "type": "BUTTONS",
                "buttons": [
                    {"type": "QUICK_REPLY", "text": FEEDBACK_YES_BUTTON},
                    {"type": "QUICK_REPLY", "text": FEEDBACK_NO_BUTTON},
                ],
            },
        ],
    }


def template_payloads() -> tuple[dict[str, object], dict[str, object]]:
    return (
        template_payload(SECURITY_TEMPLATE_NAME),
        template_payload(EXPOSURE_TEMPLATE_NAME),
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
        choices=[SECURITY_TEMPLATE_NAME, EXPOSURE_TEMPLATE_NAME],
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
        "(Meta review is required before enabling GUARD_FEEDBACK_TEMPLATE_ENABLED)."
    )


if __name__ == "__main__":
    asyncio.run(main())
