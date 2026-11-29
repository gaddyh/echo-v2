"""Guardian consent — privacy policy versioning and authorization copy.

Single source of truth for the parental authorization message presented
during Guard onboarding and for the privacy policy version it references.

Every guardian authorization must be auditable: which policy version was
accepted, which exact message was presented, and which inbound interaction
constituted acceptance. The constants and builders here feed both the
presentation (``OnboardingService``) and the persisted audit record
(``guardian_consents`` table).

Versioning rules:
- ``PRIVACY_POLICY_VERSION`` must be bumped whenever
  ``src/echo_v2/app/static/privacy.html`` changes materially. The accepted
  version (plus its SHA-256) is stored on every consent record, and past
  versions remain retrievable under ``static/privacy_archive/`` via
  ``GET /guard/privacy/versions/{version}``. The authorization message
  links to that versioned, immutable URL so the guardian reads the exact
  policy document their consent will be recorded against.
- ``CONSENT_MESSAGE_VERSION`` must be bumped whenever the authorization
  message copy changes. The exact message body is snapshotted into a
  durable consent challenge BEFORE the message is sent (see
  ``OnboardingService._send_guard_authorization``), so the consent record
  written on acceptance always reflects the versions actually presented —
  not the versions deployed at click time.
- ``tests/services/test_guard_consent.py`` fails when ``privacy.html``
  changes without a matching ``PRIVACY_POLICY_SHA256`` update, forcing the
  version bump to happen consciously.

The authorization body must stay within the WhatsApp interactive message
body limit (1024 characters for the Cloud API / 360dialog button messages).
A test enforces this; if a future copy change exceeds the limit, split the
disclosure into a plain-text message followed by a shorter interactive
consent request — never drop material disclosures to fit the limit.
"""

from __future__ import annotations

from pathlib import Path

__all__ = [
    "CONSENT_MESSAGE_VERSION",
    "GUARD_PRIVACY_PATH",
    "PRIVACY_POLICY_FILE",
    "PRIVACY_POLICY_SHA256",
    "PRIVACY_POLICY_VERSION",
    "guard_authorization_body",
    "privacy_policy_sha256",
]

GUARD_PRIVACY_PATH = "/guard/privacy"

PRIVACY_POLICY_VERSION = "2026-11-29.1"
PRIVACY_POLICY_SHA256 = (
    "2073225d63b8181e64db488de43fbfc462084cd43b8edb2a7f07fae0b12594ce"
)

CONSENT_MESSAGE_VERSION = "2026-11-29.auth.2"

PRIVACY_POLICY_FILE = (
    Path(__file__).resolve().parent.parent / "app" / "static" / "privacy.html"
)

CONSENT_MESSAGE_VERSION = "2026-11-29.auth.3"

_AUTHORIZATION_BODY_TEMPLATE = (
    "🛡️ *רגע לפני שמחברים את Echo Guard*\n"
    "\n"
    "Echo Guard נועד לעזור לך לזהות מצבים שבהם הילד שלך עשוי להזדקק לך.\n"
    "\n"
    "חשוב לנו שתהליך החיבור יהיה שקוף וברור:\n"
    "\n"
    "• השירות מנתח את שיחות הוואטסאפ של הילד לצורכי בטיחות. "
    "תוכן השיחות נשמר בשרתים למשך עד 7 ימים בלבד "
    "ועשוי לעבור עיבוד באמצעות שירותי בינה מלאכותית בענן.\n"
    "\n"
    "• המערכת מיועדת לשלוח לך התראות ממוקדות ולא לספק גישה חופשית לכל "
    "ההתכתבויות.\n"
    "\n"
    "• המערכת עשויה לטעות או להחמיץ אירועים. החיבור לוואטסאפ מבוסס על טכנולוגיה "
    "לא רשמית ועלול להתנתק.\n"
    "\n"
    "• השירות הוא כלי עזר ואינו מחליף אחריות הורית, שיקול דעת וקשר אישי עם "
    "הילד.\n"
    "\n"
    "• יש להסביר לילד על השירות בהתאם לגילו ולוודא שקיימות ההרשאות וההסכמות "
    "הנדרשות.\n"
    "\n"
    "• ניתן לנתק את החיבור בכל עת.\n"
    "\n"
    "למדיניות הפרטיות המלאה:\n"
    "{base_url}" + GUARD_PRIVACY_PATH + "/versions/" + PRIVACY_POLICY_VERSION + "\n"
    "\n"
    "בלחיצה על ״אישור״, את/ה מצהיר/ה כי את/ה ההורה או האפוטרופוס המוסמך של "
    "הילד, כי קראת את מדיניות הפרטיות ואת/ה מאשר/ת את תנאיה."
)


def guard_authorization_body(base_url: str) -> str:
    """Build the parental authorization message body.

    The returned string is both what the guardian sees (interactive button
    message body) and what gets snapshotted into the consent audit record.
    """
    return _AUTHORIZATION_BODY_TEMPLATE.format(base_url=base_url.rstrip("/"))


def privacy_policy_sha256() -> str:
    """Return the registered SHA-256 of the current ``privacy.html``.

    The digest is pinned to ``PRIVACY_POLICY_SHA256`` rather than read from
    the file at consent time, so every consent record for a given policy
    version carries an identical, reconstructable fingerprint even if the
    file is momentarily mid-edit. ``tests/services/test_guard_consent.py``
    fails when ``privacy.html`` changes without updating the constant (and
    bumping ``PRIVACY_POLICY_VERSION``), which is the deliberate drift gate.
    """
    return PRIVACY_POLICY_SHA256
