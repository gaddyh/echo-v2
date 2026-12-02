"""Print the Phase 1 feedback-enabled Guard templates (v2) as 360dialog JSON.

The v2 templates preserve the approved Baseline B Security and Exposure
headers, body wording, examples, language (``he``) and footer, and append a
usefulness question with two quick-reply buttons:

    האם ההתראה הייתה מועילה לך?
    👍 כן
    👎 לא

At send time Echo supplies a dynamic payload per button so each response can
be traced back to the exact durable scheduled notification action:

    guard:feedback:<scheduled_action_id>:yes
    guard:feedback:<scheduled_action_id>:no

This script performs NO network calls and submits NOTHING to 360dialog/Meta.
It prints the exact creation payloads for an authorized operator to review
against the currently approved templates and submit manually. Template
approval and category confirmation remain a manual production gate — see the
Phase 1 plan and the PR description.
"""

from __future__ import annotations

import argparse
import json
import sys

TEMPLATE_CATEGORY = "UTILITY"
TEMPLATE_LANGUAGE = "he"
SECURITY_TEMPLATE_NAME = "guard_security_alert_he_v2"
EXPOSURE_TEMPLATE_NAME = "guard_exposure_alert_he_v2"
FEEDBACK_QUESTION = "האם ההתראה הייתה מועילה לך?"
FEEDBACK_YES_BUTTON = "👍 כן"
FEEDBACK_NO_BUTTON = "👎 לא"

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


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--template",
        choices=[SECURITY_TEMPLATE_NAME, EXPOSURE_TEMPLATE_NAME],
        help="Print only one template payload (default: both)",
    )
    args = parser.parse_args()

    payloads = (
        (template_payload(args.template),) if args.template else template_payloads()
    )
    for payload in payloads:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    print(
        "\nNOTE: This script does NOT submit anything. Review the payloads "
        "against the currently approved templates in the 360dialog/Meta "
        "dashboard, then create and approve the new versions manually. "
        "Do not enable GUARD_FEEDBACK_TEMPLATE_ENABLED before approval.",
        file=sys.stderr,
    )


if __name__ == "__main__":
    main()
