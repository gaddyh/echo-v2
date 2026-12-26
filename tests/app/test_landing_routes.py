"""Tests for the landing page + waitlist signup routes."""

from __future__ import annotations

from html import escape
from urllib.parse import quote

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from echo_v2.app.landing_routes import _build_whatsapp_join_url, build_landing_router
from echo_v2.persistence.waitlist import InMemoryWaitlistRepository
from echo_v2.services.guard_consent import PRIVACY_POLICY_VERSION

# asyncio_mode=auto in pyproject.toml handles async tests; no pytestmark needed.

# The Echo bot's default WhatsApp number (mirrors main.py's ECHO_BOT_PHONE
# default) — used to build the /guard-v2 signup deep link.
_BOT_PHONE = "972559937256"


def _make_app(
    bot_phone: str = _BOT_PHONE,
) -> tuple[FastAPI, InMemoryWaitlistRepository]:
    repo = InMemoryWaitlistRepository()
    app = FastAPI()
    app.include_router(build_landing_router(waitlist_repo=repo, bot_phone=bot_phone))
    return app, repo


def _client(app: FastAPI) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="https://test")


# --- GET / -------------------------------------------------------------------


async def test_landing_page_serves_echo_guard_kids_html():
    app, _ = _make_app()
    async with _client(app) as client:
        resp = await client.get("/")
    assert resp.status_code == 200
    assert "text/html" in resp.headers.get("content-type", "")
    assert "Echo Guard" in resp.text
    assert (
        '<span dir="ltr">Echo <span style="color:#7558e9">Guard</span></span>'
        in resp.text
    )
    assert "לפעמים טוב" in resp.text
    assert 'id="signup"' in resp.text
    assert "שמירת טיוטת מייל" in resp.text
    assert "הטופס פותח טיוטת מייל" in resp.text
    assert "Too much WhatsApp?" not in resp.text
    # Security headers.
    assert resp.headers.get("x-content-type-options") == "nosniff"
    assert "default-src 'self'" in resp.headers.get("content-security-policy", "")


# --- POST /api/waitlist ------------------------------------------------------


async def test_waitlist_signup_success():
    app, repo = _make_app()
    async with _client(app) as client:
        resp = await client.post(
            "/api/waitlist",
            json={"name": "דנה לוי", "phone": "0546610653"},
        )
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}
    signups = await repo.list_all()
    assert len(signups) == 1
    assert signups[0].name == "דנה לוי"
    # Phone normalized to E.164.
    assert signups[0].phone_number == "+972546610653"


async def test_waitlist_signup_persists_guard_preference():
    app, repo = _make_app()
    async with _client(app) as client:
        resp = await client.post(
            "/api/waitlist",
            json={
                "name": "דנה",
                "phone": "0546610653",
                "preference": "box",
            },
        )
    assert resp.status_code == 200
    signups = await repo.list_all()
    assert signups[0].preference == "box"


async def test_waitlist_signup_rejects_invalid_preference():
    app, repo = _make_app()
    async with _client(app) as client:
        resp = await client.post(
            "/api/waitlist",
            json={
                "name": "דנה",
                "phone": "0546610653",
                "preference": "read_all_messages",
            },
        )
    assert resp.status_code == 422
    assert await repo.list_all() == []


async def test_waitlist_signup_normalizes_phone_variants():
    """Equivalent phone formats collapse to one row."""
    app, repo = _make_app()
    async with _client(app) as client:
        for phone in ["0546610653", "972546610653"]:
            resp = await client.post(
                "/api/waitlist",
                json={"name": "דנה", "phone": phone},
            )
            assert resp.status_code == 200
    signups = await repo.list_all()
    assert len(signups) == 1


async def test_waitlist_duplicate_returns_same_response():
    """A duplicate signup must be indistinguishable from a new one."""
    app, _ = _make_app()
    async with _client(app) as client:
        first = await client.post(
            "/api/waitlist",
            json={"name": "דנה", "phone": "0546610653"},
        )
        second = await client.post(
            "/api/waitlist",
            json={"name": "אחר", "phone": "0546610653"},
        )
    assert first.status_code == second.status_code == 200
    assert first.json() == second.json()


async def test_waitlist_invalid_phone_returns_422():
    app, repo = _make_app()
    async with _client(app) as client:
        resp = await client.post(
            "/api/waitlist",
            json={"name": "דנה", "phone": "123456"},
        )
    assert resp.status_code == 422
    assert await repo.list_all() == []


async def test_waitlist_empty_name_returns_422():
    app, _ = _make_app()
    async with _client(app) as client:
        resp = await client.post(
            "/api/waitlist",
            json={"name": "   ", "phone": "0546610653"},
        )
    assert resp.status_code == 422


async def test_waitlist_missing_fields_return_422():
    app, _ = _make_app()
    async with _client(app) as client:
        resp = await client.post("/api/waitlist", json={"name": "דנה"})
    assert resp.status_code == 422


async def test_waitlist_rate_limit_per_ip_short_window():
    app, _ = _make_app()
    async with _client(app) as client:
        for i in range(5):
            resp = await client.post(
                "/api/waitlist",
                headers={"x-forwarded-for": "203.0.113.10"},
                json={"name": "דנה", "phone": f"+9725466106{i:02d}"},
            )
            assert resp.status_code == 200
        resp = await client.post(
            "/api/waitlist",
            headers={"x-forwarded-for": "203.0.113.10"},
            json={"name": "דנה", "phone": "+972546611099"},
        )
    assert resp.status_code == 429


async def test_waitlist_rate_limit_uses_forwarded_ip():
    app, _ = _make_app()
    async with _client(app) as client:
        for i in range(5):
            resp = await client.post(
                "/api/waitlist",
                headers={"x-forwarded-for": "203.0.113.11"},
                json={"name": "דנה", "phone": f"+9725466106{i:02d}"},
            )
            assert resp.status_code == 200
        resp = await client.post(
            "/api/waitlist",
            headers={"x-forwarded-for": "203.0.113.12"},
            json={"name": "דנה", "phone": "+972546611099"},
        )
    assert resp.status_code == 200


async def test_waitlist_rate_limit_per_phone():
    app, _ = _make_app()
    async with _client(app) as client:
        for name in ["דנה", "אחר"]:
            resp = await client.post(
                "/api/waitlist",
                json={"name": name, "phone": "0546610653"},
            )
            assert resp.status_code == 200
        resp = await client.post(
            "/api/waitlist",
            json={"name": "שלישי", "phone": "0546610653"},
        )
    assert resp.status_code == 429


async def test_waitlist_rate_limit_per_ip_daily(monkeypatch):
    from echo_v2.app import landing_routes

    now = 1_000_000.0
    monkeypatch.setattr(landing_routes.time, "time", lambda: now)
    app, _ = _make_app()
    async with _client(app) as client:
        for i in range(20):
            if i and i % 5 == 0:
                now += 601
            resp = await client.post(
                "/api/waitlist",
                headers={"x-forwarded-for": "203.0.113.13"},
                json={"name": "דנה", "phone": f"+9725466106{i:02d}"},
            )
            assert resp.status_code == 200
        resp = await client.post(
            "/api/waitlist",
            headers={"x-forwarded-for": "203.0.113.13"},
            json={"name": "דנה", "phone": "+972546611099"},
        )
    assert resp.status_code == 429


# --- WTP, counter, OG image --------------------------------------------------


async def test_waitlist_signup_accepts_wtp():
    app, repo = _make_app()
    async with _client(app) as client:
        resp = await client.post(
            "/api/waitlist",
            json={"name": "דנה", "phone": "0546610653", "wtp": "30_70"},
        )
    assert resp.status_code == 200
    signups = await repo.list_all()
    assert signups[0].willingness_to_pay == "30_70"


async def test_waitlist_signup_without_wtp_defaults_null():
    app, repo = _make_app()
    async with _client(app) as client:
        resp = await client.post(
            "/api/waitlist",
            json={"name": "דנה", "phone": "0546610653"},
        )
    assert resp.status_code == 200
    signups = await repo.list_all()
    assert signups[0].willingness_to_pay is None


async def test_waitlist_signup_rejects_invalid_wtp():
    app, _ = _make_app()
    async with _client(app) as client:
        resp = await client.post(
            "/api/waitlist",
            json={"name": "דנה", "phone": "0546610653", "wtp": "bogus"},
        )
    assert resp.status_code == 422


async def test_guard_landing_page_remains_available():
    app, _ = _make_app()
    async with _client(app) as client:
        resp = await client.get("/guard")
    assert resp.status_code == 200
    assert "Echo Guard" in resp.text
    assert 'src="/og-guard-v2.png"' in resp.text
    assert 'id="hero-title"' in resp.text
    assert "כדאי לדעת לפני שהוא מסלים" in resp.text
    assert 'id="trust-title"' in resp.text
    assert "שקיפות מההתחלה" in resp.text
    assert "אתם בשליטה" in resp.text
    assert "פחות רעש, יותר הקשר" in resp.text
    assert 'class="alert-preview"' in resp.text
    assert "זוהה לחץ חוזר בשיחה" in resp.text
    assert "גם אחרי שהוא הביע חוסר רצון" in resp.text
    assert "התראה ממוקדת, לא הצפה" in resp.text
    assert "המחשה בלבד, המבוססת על תרחיש Gold" in resp.text
    assert 'class="signup-disclosure"' in resp.text
    assert "לא מציג להורה את כל השיחות" in resp.text
    assert 'class="section connection-section' in resp.text
    assert 'href="/guard/privacy"' in resp.text
    assert "50 המקומות הראשונים בלבד" not in resp.text
    assert "preference: preference" in resp.text

    html = resp.text
    assert html.index('id="signals"') < html.index('id="how"')
    assert html.index('id="how"') < html.index('id="connect"')
    assert html.index('id="connect"') < html.index('id="join"')
    assert html.index('id="join"') < html.index('id="trust-title"')
    assert html.index('id="trust-title"') < html.index('class="fineprint"')


async def test_guard_v2_landing_page_serves_marketing_page():
    app, _ = _make_app()
    async with _client(app) as client:
        resp = await client.get("/guard-v2")
    assert resp.status_code == 200
    assert "text/html" in resp.headers.get("content-type", "")
    html = resp.text
    # Emotional-first positioning, pricing, and supported media.
    assert "להיות שם ברגע שהם צריכים אותך" in html
    assert "גם כשהם לא מספרים" in html
    assert "חודש ראשון חינם" in html
    assert "39 ₪ לחודש" in html
    assert 'id="media"' in html
    assert "הודעות קוליות" in html
    assert "סרטוני וידאו" in html
    assert "מה קורה לילד, ומה קורה סביבו" in html
    assert "כשהילד עצמו מעורב" in html
    assert "כשמשהו חמור קורה בקבוצה" in html
    # Four fictional, keyboard-operable CSS-only examples.
    assert html.index('id="stories"') < html.index('id="signals"')
    assert html.count('name="story"') == 4
    for index in range(4):
        assert f'id="story-{index}"' in html
        assert f'id="panel-{index}"' in html
        assert f'for="story-{index}"' in html
    assert "אבל אמרתן לי שאתן לא יכולות היום" in html
    assert "זוהו סימנים אפשריים לדחייה חברתית" in html
    assert "סימנים אפשריים למצוקה רגשית" in html
    assert "התרחישים וההתרעות הם דוגמאות פיקטיביות" in html
    assert "היעדר התרעה אינו בהכרח מעיד על היעדר סכנה." in html
    assert 'src="/guard-emotional-hero.webp"' in html
    assert 'src="/guard-emotional-logo.webp"' in html
    # Consent and WhatsApp onboarding steps.
    assert "שולחים הודעה לאקו" in html
    assert "מקשרים את הוואטסאפ של הילד" in html
    assert "מקבלים התרעות" in html
    assert "בהסכמה מתאימה" in html
    # Transparency copy.
    assert "חיבור WhatsApp לא רשמי" in html
    assert "שירותי AI בענן" in html
    assert "המחשה בלבד" in html
    # No waitlist form or JavaScript — signup happens directly in WhatsApp.
    assert 'id="signup"' not in html
    assert "wl-preference" not in html
    assert "/api/waitlist" not in html
    assert "<script" not in html
    # Versioned social preview and privacy route.
    assert 'property="og:image" content="/og-guard-v4.jpg"' in html
    assert 'name="twitter:image" content="/og-guard-v4.jpg"' in html
    assert 'property="og:image:type" content="image/jpeg"' in html
    assert 'property="og:image:width" content="1200"' in html
    assert 'property="og:image:height" content="630"' in html
    assert 'href="/guard/privacy"' in html
    # Security headers.
    assert resp.headers.get("x-content-type-options") == "nosniff"
    assert "default-src 'self'" in resp.headers.get("content-security-policy", "")
    # No unresolved template placeholders remain.
    assert "{{" not in html
    # Section order: signals → layers → how → join → trust.
    assert html.index('id="signals"') < html.index('id="layers"')
    assert html.index('id="layers"') < html.index('id="how"')
    assert html.index('id="how"') < html.index('id="join"')
    assert html.index('id="join"') < html.index('id="trust"')


async def test_guard_v2_all_signup_ctas_open_whatsapp_directly():
    app, _ = _make_app()
    async with _client(app) as client:
        resp = await client.get("/guard-v2")
    html = resp.text
    join_url = (
        f"https://wa.me/{_BOT_PHONE}?text={quote('היי, אני רוצה להצטרף לאקו גארד')}"
    )
    # The nav, hero, and join-section CTAs all deep-link into WhatsApp.
    assert html.count(f'href="{join_url}"') == 3
    assert html.count("https://wa.me/") == 3
    for label in (
        "מתחילים בחינם",
        "מתחילים חודש ניסיון חינם",
        "אני רוצה להצטרף לאקו גארד",
    ):
        assert label in html
    # The pre-filled message is URL-encoded, not raw Hebrew.
    assert "?text=היי" not in html
    assert "%D7%94%D7%99%D7%99%2C%20" in html


async def test_guard_v2_join_url_uses_bot_phone_config():
    app, _ = _make_app(bot_phone="+972546610653")
    async with _client(app) as client:
        resp = await client.get("/guard-v2")
    # The phone comes from the Echo bot configuration; a "+" prefix is
    # normalized away for the wa.me link.
    assert 'href="https://wa.me/972546610653?' in resp.text


async def test_guard_v2_landing_does_not_query_waitlist_count(monkeypatch):
    app, repo = _make_app()

    async def _boom() -> int:
        raise AssertionError("waitlist count must not be queried on /guard-v2")

    monkeypatch.setattr(repo, "count", _boom)
    async with _client(app) as client:
        resp = await client.get("/guard-v2")
    assert resp.status_code == 200


def test_guard_v2_join_url_uses_exact_onboarding_phrase():
    from echo_v2.services.onboarding import _GUARD_JOIN_PHRASE

    url = _build_whatsapp_join_url(_BOT_PHONE)
    assert url == escape(
        f"https://wa.me/{_BOT_PHONE}?text={quote(_GUARD_JOIN_PHRASE)}",
        quote=True,
    )


def test_build_landing_router_rejects_invalid_bot_phone():
    repo = InMemoryWaitlistRepository()
    with pytest.raises(ValueError, match="invalid ECHO_BOT_PHONE"):
        build_landing_router(waitlist_repo=repo, bot_phone="not-a-phone")


async def test_guard_v2_signup_persists_child_details_without_legacy_signals():
    app, repo = _make_app()
    async with _client(app) as client:
        resp = await client.post(
            "/api/waitlist",
            json={
                "name": "דני כהן",
                "phone": "0546610653",
                "children_count": "2",
                "children_ages": "8, 11",
            },
        )
    assert resp.status_code == 200
    signup = (await repo.list_all())[0]
    assert signup.children_count == "2"
    assert signup.children_ages == "8, 11"
    assert signup.preference is None
    assert signup.willingness_to_pay is None


async def test_guard_v3_og_image_endpoint_serves_png():
    app, _ = _make_app()
    async with _client(app) as client:
        resp = await client.get("/og-guard-v3.png")
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "image/png"
    assert resp.content[:8] == b"\x89PNG\r\n\x1a\n"


async def test_guard_v4_og_image_endpoint_serves_jpeg():
    app, _ = _make_app()
    async with _client(app) as client:
        resp = await client.get("/og-guard-v4.jpg")
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "image/jpeg"
    assert resp.headers["cache-control"] == "public, max-age=86400"
    assert resp.content[:2] == b"\xff\xd8"
    assert resp.content[-2:] == b"\xff\xd9"


async def test_guard_v4_og_image_missing_returns_404(monkeypatch, tmp_path):
    monkeypatch.setattr(
        "echo_v2.app.landing_routes._OG_GUARD_V4_IMAGE_PATH",
        tmp_path / "missing.jpg",
    )
    app, _ = _make_app()
    async with _client(app) as client:
        resp = await client.get("/og-guard-v4.jpg")
    assert resp.status_code == 404


async def test_landing_page_has_og_tags_and_counter():
    app, _ = _make_app()
    async with _client(app) as client:
        resp = await client.get("/")
    assert resp.status_code == 200
    html = resp.text
    assert "og:title" in html
    assert "og:image" in html
    assert "{{BASE_URL}}" not in html  # template substituted
    assert 'content="/og-guard-v2.png"' in html
    assert "לפעמים טוב" in html
    # The landing page uses 50 as the default counter before live volume exists.
    assert "{{COUNTER}}" not in html
    assert "🔥 כבר 50 אנשים ברשימה" in html


async def test_landing_page_is_guard_kids_for_israeli_country_header():
    app, _ = _make_app()
    async with _client(app) as client:
        resp = await client.get("/", headers={"CF-IPCountry": "IL"})
    assert resp.status_code == 200
    assert '<html lang="he" dir="rtl">' in resp.text
    assert "Echo Guard" in resp.text
    assert "🔥 כבר 50 אנשים ברשימה" in resp.text


async def test_landing_page_is_guard_kids_without_country_header():
    app, _ = _make_app()
    async with _client(app) as client:
        resp = await client.get("/", headers={"CF-IPCountry": "US"})
    assert resp.status_code == 200
    assert '<html lang="he" dir="rtl">' in resp.text
    assert "Echo Guard" in resp.text
    assert "🔥 כבר 50 אנשים ברשימה" in resp.text


async def test_landing_page_shows_counter_above_threshold():
    """When the list crosses the threshold, the live counter appears."""
    from echo_v2.app import landing_routes

    app, repo = _make_app()
    # Stuff the repo past the threshold.
    for i in range(landing_routes._COUNTER_DISPLAY_THRESHOLD):
        await repo.add(name=f"u{i}", phone_number=f"+97250100{i:04d}")
    async with _client(app) as client:
        resp = await client.get("/")
    assert "🔥 כבר 25 אנשים ברשימה" in resp.text


async def test_og_image_endpoint_serves_png():
    app, _ = _make_app()
    async with _client(app) as client:
        resp = await client.get("/og.png")
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "image/png"
    assert resp.content[:8] == b"\x89PNG\r\n\x1a\n"


async def test_guard_og_image_endpoint_serves_png():
    app, _ = _make_app()
    async with _client(app) as client:
        resp = await client.get("/og-guard-v2.png")
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "image/png"
    assert resp.content[:8] == b"\x89PNG\r\n\x1a\n"
    assert len(resp.content) > 1_000_000


# --- Notifier ----------------------------------------------------------------


async def test_notifier_fires_on_new_signup():
    calls: list[dict] = []

    class FakeNotifier:
        async def notify(
            self,
            *,
            name,
            phone,
            willingness_to_pay=None,
            preference=None,
            children_count=None,
            children_ages=None,
        ):
            calls.append({"name": name, "phone": phone, "wtp": willingness_to_pay})

    repo = InMemoryWaitlistRepository()
    app = FastAPI()
    app.include_router(
        build_landing_router(
            waitlist_repo=repo, bot_phone=_BOT_PHONE, notifier=FakeNotifier()
        )
    )
    async with _client(app) as client:
        resp = await client.post(
            "/api/waitlist",
            json={"name": "דנה", "phone": "0546610653", "wtp": "30_70"},
        )
    assert resp.status_code == 200
    assert len(calls) == 1
    assert calls[0] == {
        "name": "דנה",
        "phone": "+972546610653",
        "wtp": "30_70",
    }


async def test_notifier_silent_on_duplicate():
    calls: list[dict] = []

    class FakeNotifier:
        async def notify(
            self,
            *,
            name,
            phone,
            willingness_to_pay=None,
            preference=None,
            children_count=None,
            children_ages=None,
        ):
            calls.append({"name": name})

    repo = InMemoryWaitlistRepository()
    app = FastAPI()
    app.include_router(
        build_landing_router(
            waitlist_repo=repo, bot_phone=_BOT_PHONE, notifier=FakeNotifier()
        )
    )
    async with _client(app) as client:
        await client.post(
            "/api/waitlist",
            json={"name": "דנה", "phone": "0546610653"},
        )
        await client.post(
            "/api/waitlist",
            json={"name": "אחר", "phone": "0546610653"},
        )
    # Only the first (new) signup triggers a notification.
    assert len(calls) == 1
    assert calls[0]["name"] == "דנה"


async def test_notifier_failure_does_not_break_signup():
    class BoomNotifier:
        async def notify(
            self,
            *,
            name,
            phone,
            willingness_to_pay=None,
            preference=None,
            children_count=None,
            children_ages=None,
        ):
            raise RuntimeError("boom")

    repo = InMemoryWaitlistRepository()
    app = FastAPI()
    app.include_router(
        build_landing_router(
            waitlist_repo=repo, bot_phone=_BOT_PHONE, notifier=BoomNotifier()
        )
    )
    async with _client(app) as client:
        resp = await client.post(
            "/api/waitlist",
            json={"name": "דנה", "phone": "0546610653"},
        )
    assert resp.status_code == 200
    signups = await repo.list_all()
    assert len(signups) == 1


async def test_notifier_receives_echo_guard_children_fields():
    """Echo Guard signups pass children_count/ages through to the notifier."""
    calls: list[dict] = []

    class FakeNotifier:
        async def notify(
            self,
            *,
            name,
            phone,
            willingness_to_pay=None,
            preference=None,
            children_count=None,
            children_ages=None,
        ):
            calls.append(
                {
                    "name": name,
                    "phone": phone,
                    "wtp": willingness_to_pay,
                    "preference": preference,
                    "children_count": children_count,
                    "children_ages": children_ages,
                }
            )

    repo = InMemoryWaitlistRepository()
    app = FastAPI()
    app.include_router(
        build_landing_router(
            waitlist_repo=repo, bot_phone=_BOT_PHONE, notifier=FakeNotifier()
        )
    )
    async with _client(app) as client:
        resp = await client.post(
            "/api/waitlist",
            json={
                "name": "דני כהן",
                "phone": "0546610653",
                "preference": "android",
                "children_count": "3",
                "children_ages": "8, 11, 14",
            },
        )
    assert resp.status_code == 200
    assert len(calls) == 1
    assert calls[0]["preference"] == "android"
    assert calls[0]["children_count"] == "3"
    assert calls[0]["children_ages"] == "8, 11, 14"


# --- GET /guard/privacy ------------------------------------------------------


async def test_guard_privacy_page_served():
    app, _ = _make_app()
    async with _client(app) as client:
        resp = await client.get("/guard/privacy")
    assert resp.status_code == 200
    assert "text/html" in resp.headers.get("content-type", "")
    assert "מדיניות פרטיות ושקיפות" in resp.text
    assert "אירועים משמעותיים" in resp.text
    assert resp.headers.get("x-content-type-options") == "nosniff"
    assert "default-src 'self'" in resp.headers.get("content-security-policy", "")


async def test_guard_privacy_page_rtl_and_commercial_launch_content():
    app, _ = _make_app()
    async with _client(app) as client:
        resp = await client.get("/guard/privacy")
    assert resp.status_code == 200
    body = resp.text
    # Hebrew RTL responsive document.
    assert 'dir="rtl"' in body
    assert 'lang="he"' in body
    assert "width=device-width" in body
    # Commercial-launch policy structure and key disclosures.
    assert "2026-11-29.1" in body
    assert "hello@gaddyh.dev" in body
    for section_title in [
        "מטרת השירות",
        "איזה מידע נאסף",
        "הודעות היסטוריות",
        "עיבוד בינה מלאכותית",
        "ספקים חיצוניים",
        "מה ההורה מקבל",
        "פרטיות של אחרים",
        "שמירת מידע, מחיקה וזכויות",
        "אבטחת מידע",
        "מגבלות החיבור ל־WhatsApp",
        "מגבלות השירות ואחריות הורית",
        "מפעיל השירות ויצירת קשר",
        "שינויים במדיניות וגרסאות",
    ]:
        assert section_title in body, f"missing policy section: {section_title}"
    # Pilot terminology must be gone from the commercial policy.
    assert "פיילוט" not in body
    # Commercial terms stay out of the privacy policy.
    assert "29 ₪" not in body
    assert "חודש ראשון חינם" not in body


# --- GET /guard/privacy/versions/{version} ------------------------------------


async def test_guard_privacy_current_version_served():
    app, _ = _make_app()
    async with _client(app) as client:
        resp = await client.get(f"/guard/privacy/versions/{PRIVACY_POLICY_VERSION}")
    assert resp.status_code == 200
    assert "text/html" in resp.headers.get("content-type", "")
    # Same document as the live page.
    live = await _get_privacy_body(app)
    assert resp.text == live


async def test_guard_privacy_archived_version_served_immutable():
    app, _ = _make_app()
    async with _client(app) as client:
        resp = await client.get("/guard/privacy/versions/2026-10-21.1")
        assert resp.status_code == 200
        assert "text/html" in resp.headers.get("content-type", "")
        archived = resp.text
        # The archived pilot policy differs from the current one and keeps
        # its original content (immutable historical snapshot).
        assert "פיילוט" in archived
        live = await _get_privacy_body(app)
        assert archived != live
        # ...and it is not the version guardians accept today.
        assert "2026-11-29.1" not in archived


async def test_guard_privacy_unknown_version_404():
    app, _ = _make_app()
    async with _client(app) as client:
        resp = await client.get("/guard/privacy/versions/1999-01-01.9")
    assert resp.status_code == 404


async def test_guard_privacy_version_rejects_invalid_paths():
    app, _ = _make_app()
    async with _client(app) as client:
        for bad in [
            "..%2F..%2Fetc%2Fpasswd",
            "2026-13-99.1",
            "abc",
            "2026-11-29.1.html",
        ]:
            resp = await client.get(f"/guard/privacy/versions/{bad}")
            assert resp.status_code == 404, bad


async def _get_privacy_body(app) -> str:
    async with _client(app) as client:
        resp = await client.get("/guard/privacy")
    assert resp.status_code == 200
    return resp.text


@pytest.mark.parametrize("name", ["boy", "girl"])
async def test_guard_story_image_endpoint_serves_png(name):
    app, _ = _make_app()
    async with _client(app) as client:
        resp = await client.get(f"/guard-story-{name}.png")
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "image/png"
    assert resp.content[:8] == b"\x89PNG\r\n\x1a\n"


@pytest.mark.parametrize("name", ["hero", "logo"])
async def test_guard_emotional_image_endpoint_serves_webp(name):
    app, _ = _make_app()
    async with _client(app) as client:
        resp = await client.get(f"/guard-emotional-{name}.webp")
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "image/webp"
    assert resp.headers["cache-control"] == "public, max-age=86400"
    assert resp.content[:4] == b"RIFF"
    assert resp.content[8:12] == b"WEBP"


async def test_waitlist_rate_limits_apply():
    """The waitlist rate limits return their distinct reasons: the phone
    limit (a duplicate signup beyond the allowed count), the short IP
    window limit and the daily IP limit."""
    app, _ = _make_app()
    async with _client(app) as client:
        # Phone limit: 2 submissions with distinct names per phone.
        first = await client.post(
            "/api/waitlist", json={"name": "A", "phone": "0546610999"}
        )
        second = await client.post(
            "/api/waitlist", json={"name": "B", "phone": "0546610999"}
        )
        third = await client.post(
            "/api/waitlist", json={"name": "C", "phone": "0546610999"}
        )
    assert first.status_code == 200
    assert second.status_code == 200
    assert third.status_code == 429
    assert third.json()["detail"] == "rate limited"
