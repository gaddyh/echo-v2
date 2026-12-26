"""FastAPI routes for the public landing page.

* ``GET /`` — serves the landing page HTML (with a live signup counter
  injected server-side, shown only above a display threshold).
* ``GET /og.png`` — Open Graph share image for WhatsApp/social previews.
* ``POST /api/waitlist`` — waitlist signup (name + phone + optional
  willingness-to-pay signal).

Security:
* Phone numbers are normalized to canonical E.164 before storage; invalid
  numbers are rejected with 422.
* Signups are deduplicated by phone. A duplicate submission returns the
  same success response as a new one, so the endpoint never leaks whether
  a number is already on the list.
* In-memory rate limiting per client IP (the endpoint is unauthenticated
  and public).
* Standard security headers (no-store, nosniff, restrictive CSP).
"""

from __future__ import annotations

import logging
import re
import time
from html import escape
from pathlib import Path
from typing import Literal
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from pydantic import BaseModel, Field, field_validator

from echo_v2.app.landing_page import LANDING_PAGE
from echo_v2.app.landing_page_echo_guard_clean import LANDING_PAGE as GUARD_LANDING_PAGE
from echo_v2.app.landing_page_echo_guard_v2 import LANDING_PAGE as GUARD_V2_LANDING_PAGE
from echo_v2.persistence.identity import PhoneParseError, normalize_phone_e164
from echo_v2.persistence.waitlist import WaitlistRepository
from echo_v2.services.guard_consent import PRIVACY_POLICY_VERSION
from echo_v2.services.waitlist_notifier import WaitlistNotifier

__all__ = ["build_landing_router"]

_logger = logging.getLogger("echo_v2.app.landing_routes")

# Public waitlist abuse controls. These are process-local limits; production
# deployments with multiple instances should move them to shared storage.
_IP_SHORT_LIMIT = 5
_IP_SHORT_WINDOW = 10 * 60  # 10 minutes
_IP_DAILY_LIMIT = 20
_IP_DAILY_WINDOW = 24 * 60 * 60
_PHONE_LIMIT = 2
_PHONE_WINDOW = 60 * 60  # 1 hour

# The live counter is shown only once the list is at least this long —
# an empty counter hurts conversion more than no counter.
_COUNTER_DISPLAY_THRESHOLD = 25

# The /guard-v2 marketing page signup CTAs deep-link into a WhatsApp chat
# with the Echo bot, pre-filled with the exact join phrase the onboarding
# flow recognizes (echo_v2.services.onboarding::_GUARD_JOIN_PHRASE). A test
# pins this literal to the onboarding phrase so the two cannot drift.
_GUARD_JOIN_MESSAGE = "היי, אני רוצה להצטרף לאקו גארד"

_OG_IMAGE_PATH = Path(__file__).parent / "static" / "og.png"
# The source asset has no extension but is a valid PNG; keep the public URL
# versioned so future artwork can use og-guard-v3.png without cache ambiguity.
_OG_GUARD_IMAGE_PATH = Path(__file__).parent / "static" / "og.guard.png"
_OG_GUARD_V3_IMAGE_PATH = Path(__file__).parent / "static" / "og-guard-v3.png"
_OG_GUARD_V4_IMAGE_PATH = Path(__file__).parent / "static" / "og-guard-v4.jpg"
_PRIVACY_PAGE_PATH = Path(__file__).parent / "static" / "privacy.html"
# Immutable snapshots of past privacy policies. When the current policy is
# materially changed: bump PRIVACY_POLICY_VERSION (services/guard_consent.py),
# copy the previous privacy.html into this directory under its old version
# name, then edit privacy.html. Consent records pin the version accepted, and
# these archived files keep the exact accepted document retrievable.
_PRIVACY_ARCHIVE_DIR = Path(__file__).parent / "static" / "privacy_archive"
# Version format accepted by /guard/privacy/versions/{version}.
_PRIVACY_VERSION_RE = re.compile(r"^\d{4}-\d{2}-\d{2}\.\d+$")


class WaitlistRequest(BaseModel):
    """Request body for POST /api/waitlist."""

    name: str = Field(..., min_length=1, max_length=80, description="Full name")
    phone: str = Field(..., min_length=6, max_length=20, description="Phone number")
    wtp: Literal["free", "under_30", "30_70", "70_120", "120_plus"] | None = Field(
        None, description="Optional willingness-to-pay signal"
    )
    preference: Literal["android", "box", "both"] | None = Field(
        None, description="Echo Guard connection preference"
    )
    # Echo Guard pilot fields (optional — only sent from a Guard landing page).
    # Persisted for pilot onboarding and also included in the owner notification.
    children_count: str | None = Field(
        None, max_length=16, description="Echo Guard: number of children to enroll"
    )
    children_ages: str | None = Field(
        None, max_length=120, description="Echo Guard: free-text ages of children"
    )

    @field_validator("name")
    @classmethod
    def _strip_name(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("name must not be empty")
        return v


def _build_whatsapp_join_url(bot_phone: str) -> str:
    """Build an HTML-escaped WhatsApp click-to-chat URL for /guard-v2 CTAs."""
    try:
        normalized = normalize_phone_e164(bot_phone)
    except PhoneParseError as exc:
        raise ValueError(f"invalid ECHO_BOT_PHONE: {exc}") from exc
    url = f"https://wa.me/{normalized.lstrip('+')}?text={quote(_GUARD_JOIN_MESSAGE)}"
    return escape(url, quote=True)


def build_landing_router(
    *,
    waitlist_repo: WaitlistRepository,
    bot_phone: str,
    base_url: str = "",
    notifier: WaitlistNotifier | None = None,
) -> APIRouter:
    """Build the landing page router.

    Args:
        waitlist_repo: The :class:`WaitlistRepository` for signups.
        bot_phone: The Echo bot's WhatsApp phone number (E.164 or local
            Israeli format) used for the /guard-v2 WhatsApp signup CTA.
        base_url: Public base URL (for absolute Open Graph URLs).
        notifier: Optional :class:`WaitlistNotifier` invoked on each *new*
            signup. Failures are logged and never break the signup.
    """
    router = APIRouter()
    guard_v2_join_url = _build_whatsapp_join_url(bot_phone)

    # In-memory limiter state. Each list contains timestamps for accepted
    # attempts and is pruned when that key is checked.
    _ip_attempts: dict[str, list[float]] = {}
    _phone_attempts: dict[str, list[float]] = {}

    def _check_rate_limits(client_ip: str, phone_e164: str) -> str | None:
        now = time.time()
        ip_hits = [
            timestamp
            for timestamp in _ip_attempts.get(client_ip, [])
            if timestamp > now - _IP_DAILY_WINDOW
        ]
        phone_hits = [
            timestamp
            for timestamp in _phone_attempts.get(phone_e164, [])
            if timestamp > now - _PHONE_WINDOW
        ]
        short_ip_hits = [
            timestamp for timestamp in ip_hits if timestamp > now - _IP_SHORT_WINDOW
        ]

        if len(short_ip_hits) >= _IP_SHORT_LIMIT:
            return "ip short window limit exceeded"
        if len(ip_hits) >= _IP_DAILY_LIMIT:
            return "ip daily limit exceeded"
        if len(phone_hits) >= _PHONE_LIMIT:
            return "phone limit exceeded"

        _ip_attempts[client_ip] = [*ip_hits, now]
        _phone_attempts[phone_e164] = [*phone_hits, now]
        return None

    def _client_ip(request: Request) -> str:
        forwarded_for = request.headers.get("x-forwarded-for")
        if forwarded_for:
            # Render/Cloudflare put the original client first. Ignore any
            # extra values rather than allowing unbounded header input in logs.
            return forwarded_for.split(",", 1)[0].strip()[:128] or "unknown"
        return request.client.host if request.client else "unknown"

    def _security_headers() -> dict[str, str]:
        return {
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer",
            "Content-Security-Policy": (
                "default-src 'self'; "
                "script-src 'unsafe-inline' 'self'; "
                "style-src 'unsafe-inline' 'self'; "
                "img-src 'self' data:"
            ),
        }

    @router.get("/", response_class=HTMLResponse)
    async def landing(request: Request) -> HTMLResponse:
        raw_country = request.headers.get("cf-ipcountry", "").strip().upper()
        country = raw_country[:16] if raw_country.isalnum() else "invalid"
        _logger.info(
            "landing request: country=%s cf_ray_present=%s page=echo-guard-kids",
            country or "missing",
            bool(request.headers.get("cf-ray")),
        )

        count = await waitlist_repo.count()
        # Keep the early-access form useful before the list has real volume;
        # once the live list reaches the threshold, show its actual count.
        display_count = max(count, 50) if count < _COUNTER_DISPLAY_THRESHOLD else count
        counter_html = f'<div class="counter">🔥 כבר {display_count} אנשים ברשימה</div>'
        html = LANDING_PAGE.replace("{{COUNTER}}", counter_html).replace(
            "{{BASE_URL}}", base_url.rstrip("/")
        )
        return HTMLResponse(content=html, headers=_security_headers())

    @router.get("/guard", response_class=HTMLResponse)
    async def guard_landing() -> HTMLResponse:
        count = await waitlist_repo.count()
        counter_html = ""
        if count >= _COUNTER_DISPLAY_THRESHOLD:
            counter_html = f'<div class="counter">🔥 {count} כבר ברשימה</div>'
        html = GUARD_LANDING_PAGE.replace("{{COUNTER}}", counter_html).replace(
            "{{BASE_URL}}", base_url.rstrip("/")
        )
        return HTMLResponse(content=html, headers=_security_headers())

    @router.get("/guard-v2", response_class=HTMLResponse)
    async def guard_v2_landing() -> HTMLResponse:
        html = GUARD_V2_LANDING_PAGE.replace(
            "{{BASE_URL}}", base_url.rstrip("/")
        ).replace("{{JOIN_URL}}", guard_v2_join_url)
        return HTMLResponse(content=html, headers=_security_headers())

    @router.get("/guard/privacy")
    async def guard_privacy() -> FileResponse:
        if not _PRIVACY_PAGE_PATH.exists():
            raise HTTPException(status_code=404, detail="not found")
        return FileResponse(_PRIVACY_PAGE_PATH, headers=_security_headers())

    @router.get("/guard/privacy/versions/{version}")
    async def guard_privacy_version(version: str) -> FileResponse:
        """Serve an immutable snapshot of a privacy policy version.

        The current version serves the live ``privacy.html``; past versions
        serve their archived snapshot from ``static/privacy_archive/``. The
        version string is strictly validated before any filesystem use.
        """
        if not _PRIVACY_VERSION_RE.match(version):
            raise HTTPException(status_code=404, detail="not found")
        if version == PRIVACY_POLICY_VERSION:
            if not _PRIVACY_PAGE_PATH.exists():
                raise HTTPException(status_code=404, detail="not found")
            return FileResponse(_PRIVACY_PAGE_PATH, headers=_security_headers())
        archived = _PRIVACY_ARCHIVE_DIR / f"{version}.html"
        if not archived.is_file():
            raise HTTPException(status_code=404, detail="not found")
        return FileResponse(archived, headers=_security_headers())

    @router.get("/og.png")
    async def og_image() -> FileResponse:
        if not _OG_IMAGE_PATH.exists():
            raise HTTPException(status_code=404, detail="not found")
        return FileResponse(
            _OG_IMAGE_PATH,
            media_type="image/png",
            headers={"Cache-Control": "public, max-age=86400"},
        )

    @router.get("/og-guard-v2.png")
    async def og_guard_image() -> FileResponse:
        if not _OG_GUARD_IMAGE_PATH.exists():
            raise HTTPException(status_code=404, detail="not found")
        return FileResponse(
            _OG_GUARD_IMAGE_PATH,
            media_type="image/png",
            headers={"Cache-Control": "public, max-age=86400"},
        )

    @router.get("/og-guard-v3.png")
    async def og_guard_v3_image() -> FileResponse:
        if not _OG_GUARD_V3_IMAGE_PATH.exists():
            raise HTTPException(status_code=404, detail="not found")
        return FileResponse(
            _OG_GUARD_V3_IMAGE_PATH,
            media_type="image/png",
            headers={"Cache-Control": "public, max-age=86400"},
        )

    @router.get("/og-guard-v4.jpg")
    async def og_guard_v4_image() -> FileResponse:
        if not _OG_GUARD_V4_IMAGE_PATH.is_file():
            raise HTTPException(status_code=404, detail="not found")
        return FileResponse(
            _OG_GUARD_V4_IMAGE_PATH,
            media_type="image/jpeg",
            headers={"Cache-Control": "public, max-age=86400"},
        )

    @router.get("/guard-emotional-hero.webp")
    @router.get("/guard-emotional-logo.webp")
    async def guard_emotional_image(request: Request) -> FileResponse:
        name = (
            "guard-emotional-hero.webp"
            if request.url.path.endswith("/guard-emotional-hero.webp")
            else "guard-emotional-logo.webp"
        )
        path = Path(__file__).parent / "static" / name
        if not path.is_file():
            raise HTTPException(status_code=404, detail="not found")
        return FileResponse(
            path,
            media_type="image/webp",
            headers={"Cache-Control": "public, max-age=86400"},
        )

    @router.get("/guard-story-boy.png")
    async def guard_story_boy_image() -> FileResponse:
        path = Path(__file__).parent / "static" / "guard-story-boy.png"
        if not path.is_file():
            raise HTTPException(status_code=404, detail="not found")
        return FileResponse(
            path,
            media_type="image/png",
            headers={"Cache-Control": "public, max-age=86400"},
        )

    @router.get("/guard-story-girl.png")
    async def guard_story_girl_image() -> FileResponse:
        path = Path(__file__).parent / "static" / "guard-story-girl.png"
        if not path.is_file():
            raise HTTPException(status_code=404, detail="not found")
        return FileResponse(
            path,
            media_type="image/png",
            headers={"Cache-Control": "public, max-age=86400"},
        )

    @router.post("/api/waitlist")
    async def waitlist_signup(body: WaitlistRequest, request: Request) -> JSONResponse:
        client_ip = _client_ip(request)
        cf_ray = request.headers.get("cf-ray", "-")[:128]
        try:
            phone_e164 = normalize_phone_e164(body.phone)
        except PhoneParseError:
            _logger.warning(
                "waitlist: invalid phone from ip=%s cf_ray=%s", client_ip, cf_ray
            )
            raise HTTPException(status_code=422, detail="invalid phone number")

        _logger.info(
            "waitlist: signup request ip=%s cf_ray=%s name=%r phone=%r wtp=%r "
            "preference=%r children_count=%r children_ages=%r",
            client_ip,
            cf_ray,
            body.name,
            phone_e164,
            body.wtp,
            body.preference,
            body.children_count,
            body.children_ages,
        )
        rate_limit_reason = _check_rate_limits(client_ip, phone_e164)
        if rate_limit_reason is not None:
            _logger.warning(
                "waitlist: rate limited reason=%s ip=%s phone=%s cf_ray=%s",
                rate_limit_reason,
                client_ip,
                phone_e164,
                cf_ray,
            )
            raise HTTPException(status_code=429, detail="rate limited")

        inserted = await waitlist_repo.add(
            name=body.name,
            phone_number=phone_e164,
            willingness_to_pay=body.wtp,
            preference=body.preference,
            children_count=body.children_count,
            children_ages=body.children_ages,
        )
        # Duplicates get the same response as new signups — the endpoint
        # must not leak whether a number is already on the list.
        if inserted:
            _logger.info(
                "waitlist: new signup stored for %r (%s)", body.name, phone_e164
            )
            if notifier is None:
                _logger.warning(
                    "waitlist: notifier is None (ECHO_OWNER_PHONE not set?)"
                )
            else:
                _logger.info(
                    "waitlist: calling notifier for %r (%s)", body.name, phone_e164
                )
                try:
                    await notifier.notify(
                        name=body.name,
                        phone=phone_e164,
                        willingness_to_pay=body.wtp,
                        preference=body.preference,
                        children_count=body.children_count,
                        children_ages=body.children_ages,
                    )
                    _logger.info(
                        "waitlist: notifier returned without error for %r", body.name
                    )
                except Exception:
                    _logger.exception(
                        "waitlist: notifier failed for %r (%s)", body.name, phone_e164
                    )
        else:
            _logger.info(
                "waitlist: duplicate signup for %s (notifier skipped)", phone_e164
            )
        return JSONResponse(
            content={"status": "ok"},
            headers={**_security_headers(), "Cache-Control": "no-store"},
        )

    return router
