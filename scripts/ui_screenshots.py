"""Screenshot check for both workspaces: the platform admin console and the business portal.

Signs in to a locally running dashboard (``local_dev_server.py`` against a disposable,
seeded database), opens each main page at desktop, tablet, Android and iPhone widths, saves a
full-page screenshot of each, and fails when a page is broken:

- the page answers with an HTTP error, or lands somewhere other than expected
  (for example the sign-in page, or a redirect that went to the wrong place);
- the browser reports a JavaScript error, a console error, or a failed same-origin
  request (stylesheet, script, image);
- below desktop width the page is wider than the screen (horizontal scrolling);
- the phone navigation drawer does not open and close.

Business portal pages need the local identity to be a member of the seeded businesses:
owner of Test Bakery (22222222-...) and staff of the seeded Cindy fixture (11111111-...).
CI inserts both rows; staff pages also check that an owner-only page answers 403.

It does not compare pixels against stored images: the screenshots are uploaded by CI
so a reviewer can see each pull request's pages. ``report.md`` in the output folder
lists every page and any problem found.

Environment:
    UI_BASE_URL        dashboard origin (default http://127.0.0.1:5055)
    LOCAL_DEV_EMAIL    the local-only sign-in configured for local_dev_server.py
    LOCAL_DEV_PASSWORD
    UI_SCREENSHOT_DIR  output folder (default ui-screenshots)

Never point this at a shared or production dashboard: it signs in with the local
development identity only and is meant for a throwaway database.
"""

from __future__ import annotations

import json
import os
import sys
import uuid
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import sync_playwright

# Seeded businesses (db/seeds/0001_dev_seed.sql).
CINDY = "11111111-1111-4111-8111-111111111111"
TEST_BAKERY = "22222222-2222-4222-8222-222222222222"

LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1", "[::1]"}


@dataclass(frozen=True)
class Page:
    name: str
    path: str
    # Path (without query) the browser must end on; defaults to ``path`` without its query.
    expect_path: str | None = None
    # HTTP status the page itself must answer with (403/404 checks).
    expect_status: int = 200
    # Optional CSS selector clicked (first visible match) before the screenshot: opens the chat
    # info panel or the "More" menu so the shot shows it.
    click: str | None = None


PAGES: tuple[Page, ...] = (
    Page("admin_overview", "/"),
    Page("admin_alerts", "/alerts"),
    Page("businesses", "/tenants"),
    Page("onboard_business", "/tenants/onboard"),
    Page("people_and_access", "/members"),
    Page("studio_home", "/studio"),
    Page("evaluations_leaderboard", "/bot-quality/leaderboard"),
    Page("playground", "/playground"),
    Page("menu_simulator", "/playground/menu"),
    Page("business_overview", f"/tenants/{CINDY}"),
    Page("business_profile", f"/tenants/{CINDY}/profile"),
    Page("studio_overview", f"/tenants/{CINDY}/studio"),
    Page("studio_instructions", f"/tenants/{CINDY}/studio?s=instructions"),
    Page("studio_knowledge", f"/tenants/{CINDY}/studio?s=knowledge"),
    Page("studio_behaviour", f"/tenants/{CINDY}/studio?s=behaviour"),
    Page("studio_channel", f"/tenants/{CINDY}/studio?s=channel"),
    Page("studio_test", f"/tenants/{CINDY}/studio?s=test"),
    Page("studio_quality", f"/tenants/{CINDY}/studio?s=quality"),
    Page("studio_advanced", f"/tenants/{CINDY}/studio?s=advanced"),
    # The old Rules / AI page must keep redirecting into the Studio.
    Page("rules_redirect", f"/tenants/{CINDY}/rules", expect_path=f"/tenants/{CINDY}/studio"),
    Page("business_conversations", f"/tenants/{CINDY}/customers"),
    Page("business_handovers", f"/tenants/{CINDY}/handovers"),
    Page("business_catalogue", f"/tenants/{CINDY}/catalogue"),
    Page("business_quotations", f"/tenants/{CINDY}/quotations"),
    # Platform-admin Bookings switch (Phase 2a).
    Page("business_bookings_switch", f"/tenants/{CINDY}/bookings"),
    Page("business_new_quotation", f"/tenants/{CINDY}/quotations/new"),
    Page("business_whatsapp", f"/tenants/{CINDY}/whatsapp"),
    # Readiness panel: shown for a non-active channel (seeded channels are active, so the CI
    # run adds a pending one first; see the ui-screenshots job).
    Page("business_whatsapp_activation", f"/tenants/{TEST_BAKERY}/whatsapp"),
    Page("business_members", f"/tenants/{CINDY}/members"),
    Page("business_subscription", f"/tenants/{CINDY}/subscription"),
    Page("business_audit", f"/tenants/{CINDY}/audit"),
    Page("business_playground", f"/tenants/{CINDY}/playground"),
    Page("second_business_studio", f"/tenants/{TEST_BAKERY}/studio"),
)

OWNER_T = f"/t/{TEST_BAKERY}"
STAFF_T = f"/t/{CINDY}"
ADMIN_EXTRA: tuple[Page, ...] = (
    Page("admin_not_found", "/no-such-page", expect_status=404),
    Page("prospect_audit", "/prospect-audit"),      # T1039: the upload page
)
BUSINESS_PAGES: tuple[Page, ...] = (
    Page("biz_select", "/t/select"),
    # T1024: the business dashboard opens on Chats; Overview is "Insights" in the More menu.
    Page("biz_chats", f"{OWNER_T}/inbox"),
    Page("biz_chats_unread", f"{OWNER_T}/inbox?view=unread"),
    Page("biz_chats_needs_you", f"{OWNER_T}/inbox?view=needs_you"),
    Page("biz_chats_search_empty", f"{OWNER_T}/inbox?q=zzz-no-such-chat"),
    Page("biz_more_menu", f"{OWNER_T}/inbox", click="[data-nav-open]"),
    Page("biz_overview", f"{OWNER_T}/"),
    # T1034: the reply-time page (empty state on the seeded fixture; the card is on biz_overview).
    Page("biz_response_times", f"{OWNER_T}/insights/response-times"),
    Page("biz_response_times_90d", f"{OWNER_T}/insights/response-times?days=90"),
    Page("biz_catalogue", f"{OWNER_T}/catalogue"),
    Page("biz_quotations", f"{OWNER_T}/quotations"),
    Page("biz_handovers", f"{OWNER_T}/handovers", expect_path=f"{OWNER_T}/inbox"),
    Page("biz_customers", f"{OWNER_T}/enquiries"),
    # T1061: these four are admin-only; a business owner is sent to the page that replaces them.
    Page("biz_broadcasts", f"{OWNER_T}/broadcasts", expect_path=f"{OWNER_T}/promotions"),
    Page("biz_promotions", f"{OWNER_T}/promotions"),
    Page("biz_templates", f"{OWNER_T}/templates", expect_path=f"{OWNER_T}/promotions"),
    Page("biz_automations", f"{OWNER_T}/automations", expect_path=f"{OWNER_T}/quotations"),
    Page("biz_bot_studio", f"{OWNER_T}/bot-quality", expect_path=f"{OWNER_T}/"),
    Page("biz_whatsapp", f"{OWNER_T}/whatsapp"),
    Page("biz_settings", f"{OWNER_T}/settings"),
    # Bookings setup screens (Phase 2a). The run enables bookings for the seeded Test Bakery through
    # the platform-admin switch and adds one service and one specialist (_seed_bookings), so
    # these pages render with data; the detail pages are added at run time with real ids.
    # Phase 2b: the calendar is the Bookings landing page; the busy day, week, detail and
    # new-booking-with-slots pages are added at run time (_seed_bookings) with real ids.
    Page("biz_bookings", f"{OWNER_T}/bookings"),
    Page("biz_bookings_calendar_empty", f"{OWNER_T}/bookings?date=2030-01-16"),
    Page("biz_bookings_list", f"{OWNER_T}/bookings/list"),
    Page("biz_bookings_new", f"{OWNER_T}/bookings/new"),
    Page("biz_bookings_services", f"{OWNER_T}/bookings/services"),
    Page("biz_bookings_service_new", f"{OWNER_T}/bookings/services/new"),
    Page("biz_bookings_team", f"{OWNER_T}/bookings/team"),
    Page("biz_bookings_staff_new", f"{OWNER_T}/bookings/team/new"),
    Page("biz_bookings_settings", f"{OWNER_T}/bookings/settings"),
    # Phase 5a: the owner-only Insights page (default 30 days, then a custom range with data below).
    Page("biz_bookings_insights", f"{OWNER_T}/bookings/analytics"),
    # Bookings are off for the seeded Cindy fixture (products model): every bookings route is a 404.
    Page("staff_bookings_off", f"{STAFF_T}/bookings/services", expect_status=404),
    # The seeded Cindy fixture has no conversations: the connected, nothing-yet screen (staff view).
    Page("staff_chats_no_messages", f"{STAFF_T}/inbox"),
    Page("staff_catalogue", f"{STAFF_T}/catalogue"),
    Page("staff_settings_denied", f"{STAFF_T}/settings", expect_status=403),
    Page("biz_not_found", f"{OWNER_T}/no-such-page", expect_status=404),
)
# Plan tiers (T1032): with the local server enforcing plan limits, the seeded Test Bakery is put
# on Starter for these pages (the upgrade screen, the lock beside gated features in the navigation,
# the soft-limit notice and the Usage card); every other business page above is captured on Growth
# so it still shows the real page. _use_plan() switches the plan through the application role.
BOOKINGS_OFF_PAGES = (
    Page("biz_bookings_off_services", f"{OWNER_T}/bookings/services"),
    Page("biz_bookings_off_settings", f"{OWNER_T}/bookings/settings"),
    Page("biz_bookings_off_team", f"{OWNER_T}/bookings/team"),
    Page("biz_bookings_off_calendar", f"{OWNER_T}/bookings"),
    Page("biz_bookings_off_new", f"{OWNER_T}/bookings/new"),
)

PLAN_PAGES: tuple[Page, ...] = (
    Page("plan_upgrade_quotations", f"{OWNER_T}/quotations"),
    Page("plan_upgrade_templates", f"{OWNER_T}/templates", expect_path=f"{OWNER_T}/promotions"),
    Page("plan_upgrade_broadcasts", f"{OWNER_T}/broadcasts", expect_path=f"{OWNER_T}/promotions"),
    Page("plan_upgrade_automations_nav_locks", f"{OWNER_T}/automations", expect_path=f"{OWNER_T}/quotations"),
    Page("plan_overview_usage_notice", f"{OWNER_T}/"),
    Page("plan_settings_usage_card", f"{OWNER_T}/settings"),
    Page("plan_more_menu_locks", f"{OWNER_T}/inbox", click="[data-nav-open]"),
)
#: T1048: the same screens with the AI paused at 150% (tenant side), then the Samma admin page.
PLAN_PAUSED_PAGES: tuple[Page, ...] = (
    Page("plan_overview_ai_paused_banner", f"{OWNER_T}/"),
    Page("plan_settings_ai_paused_usage_card", f"{OWNER_T}/settings"),
)
PLAN_PAUSED_ADMIN_PAGES: tuple[Page, ...] = (
    Page("admin_subscription_extra_ai_replies", f"/tenants/{TEST_BAKERY}/subscription"),
)
#: T1049: Growth at 150% of broadcast recipients (3,000 of 2,000 included), Starter at 150% of
#: bookings (225 of 150), then the Samma admin pages (Meta count, export button).
PLAN_BROADCAST_PAGES: tuple[Page, ...] = (
    Page("plan_overview_broadcast_paused", f"{OWNER_T}/"),
    Page("plan_settings_broadcast_paused_usage_card", f"{OWNER_T}/settings"),
)
PLAN_BOOKINGS_PAGES: tuple[Page, ...] = (
    Page("plan_overview_bookings_upgrade_prompt", f"{OWNER_T}/"),
    Page("plan_settings_usage_card_numbers", f"{OWNER_T}/settings"),
)
ADMIN_STARTER_PAGES: tuple[Page, ...] = (
    Page("admin_subscription_meta_count", f"/tenants/{TEST_BAKERY}/subscription"),
    Page("admin_tenants_meta_column", "/tenants"),
    Page("admin_audit_export_not_business", f"/tenants/{TEST_BAKERY}/audit"),
)
ADMIN_BUSINESS_PAGES: tuple[Page, ...] = (
    Page("admin_audit_export_business", f"/tenants/{TEST_BAKERY}/audit"),
)
PUBLIC_PAGES: tuple[Page, ...] = (
    Page("offline", "/offline"),
    # T1041: the privacy policy, with the WhatsApp Business app chat-history paragraph.
    Page("privacy", "/privacy"),
)

VIEWPORTS = {
    "desktop": {"width": 1440, "height": 900},
    "tablet": {"width": 768, "height": 1024},
    "android": {"width": 412, "height": 915},
    "iphone": {"width": 390, "height": 844},
}


@dataclass
class Result:
    page: Page
    viewport: str
    file: str = ""
    problems: list[str] = field(default_factory=list)


def _require_loopback(base_url: str) -> str:
    parts = urlsplit(base_url)
    if parts.scheme != "http" or (parts.hostname or "") not in LOOPBACK_HOSTS:
        raise SystemExit("UI_BASE_URL must be a loopback http:// address (local dashboard only).")
    return base_url.rstrip("/")


def _sign_in(page, base_url: str, email: str, password: str, path: str = "/login") -> None:
    page.goto(f"{base_url}{path}", wait_until="networkidle")
    page.fill("input[name=email]", email)
    page.fill("input[name=password]", password)
    with page.expect_navigation(wait_until="networkidle"):
        page.click("form button[type=submit], form input[type=submit]")
    if urlsplit(page.url).path.rstrip("/").endswith("/login"):
        raise SystemExit("Sign-in failed: still on the sign-in page.")


def _check(page, base_url: str, target: Page, viewport: str, out_dir: Path) -> Result:
    result = Result(target, viewport)
    origin = urlsplit(base_url).netloc
    events: list[str] = []

    def on_console(msg):
        # The browser logs the page's own intended 403/404 as a "failed resource".
        if target.expect_status != 200 and f"status of {target.expect_status}" in msg.text:
            return
        if msg.type == "error":
            events.append(f"console error: {msg.text[:300]}")

    def on_page_error(error):
        events.append(f"JavaScript error: {str(error)[:300]}")

    target_url = f"{base_url}{target.path}"

    def on_response(response):
        if response.url == target_url and response.status == target.expect_status:
            return
        if urlsplit(response.url).netloc == origin and response.status >= 400:
            events.append(f"HTTP {response.status} for {urlsplit(response.url).path}")

    def on_request_failed(request):
        if urlsplit(request.url).netloc == origin:
            events.append(f"request failed: {urlsplit(request.url).path} ({request.failure})")

    page.on("console", on_console)
    page.on("pageerror", on_page_error)
    page.on("response", on_response)
    page.on("requestfailed", on_request_failed)
    try:
        try:
            response = page.goto(f"{base_url}{target.path}", wait_until="networkidle")
        except PlaywrightError as error:
            result.problems.append(f"could not load: {str(error).splitlines()[0]}")
            return result

        status = response.status if response else None
        if status != target.expect_status:
            result.problems.append(f"page answered HTTP {status}, expected {target.expect_status}")
        expected = target.expect_path or target.path.split("?", 1)[0]
        landed = urlsplit(page.url).path
        if landed.rstrip("/") != expected.rstrip("/"):
            result.problems.append(f"ended on {landed}, expected {expected}")

        if viewport != "desktop":
            overflow = page.evaluate(
                "() => document.documentElement.scrollWidth - window.innerWidth"
            )
            if overflow > 1:
                result.problems.append(f"wider than the phone screen by {overflow}px")

        title = page.title()
        if "tenant" in title.lower():
            result.problems.append(f"page title says 'tenant': {title}")

        if target.click:
            opener = page.locator(target.click).locator("visible=true").first
            if opener.count() == 0:
                result.problems.append(f"nothing to click for {target.click!r}")
            else:
                opener.click()
                page.wait_for_timeout(450)

        file_name = f"{viewport}/{target.name}.png"
        (out_dir / viewport).mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(out_dir / file_name), full_page=True)
        result.file = file_name
    finally:
        page.remove_listener("console", on_console)
        page.remove_listener("pageerror", on_page_error)
        page.remove_listener("response", on_response)
        page.remove_listener("requestfailed", on_request_failed)

    # Keep each distinct browser problem once, in order.
    for event in dict.fromkeys(events):
        result.problems.append(event)
    return result


def _write_report(results: list[Result], out_dir: Path) -> None:
    failed = [r for r in results if r.problems]
    lines = [
        "# UI screenshot check",
        "",
        f"{len(results)} checks ({len(VIEWPORTS)} widths), "
        f"**{len(failed)} with problems**.",
        "",
        "| Page | Width | Screenshot | Problems |",
        "|---|---|---|---|",
    ]
    for r in results:
        problems = "<br>".join(p.replace("|", "\\|") for p in r.problems) or "none"
        shot = f"[{r.file}]({r.file})" if r.file else "-"
        lines.append(f"| {r.page.name} (`{r.page.path}`) | {r.viewport} | {shot} | {problems} |")
    (out_dir / "report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    (out_dir / "report.json").write_text(
        json.dumps(
            [
                {"page": r.page.name, "path": r.page.path, "viewport": r.viewport,
                 "screenshot": r.file, "problems": r.problems}
                for r in results
            ],
            indent=2,
        ),
        encoding="utf-8",
    )


def _ensure_pending_channel(page, base_url: str) -> None:
    """Record one fake pending channel for the seeded Test Bakery so the activation
    readiness panel (shown only for non-active channels) has something to render.
    Disposable database only; reuses the channel on a re-run."""
    url = f"{base_url}/tenants/{TEST_BAKERY}/whatsapp"
    page.goto(url, wait_until="networkidle")
    if page.locator("section.readiness").count():
        return
    form = page.locator("form[action$='/whatsapp/connect']")
    form.locator("input[name=phone_number_id]").fill("ui-check-pending-001")
    form.locator("input[name=display_phone_number]").fill("+254700000099")
    form.locator("input[name=confirm_slug]").fill(
        form.locator("input[name=confirm_slug]").get_attribute("placeholder") or "")
    with page.expect_navigation(wait_until="networkidle"):
        form.locator("button[type=submit]").click()


# T1042: the starter-template states on the Automations page and the connection-page notice.
_STARTER_ROWS = (("quotation_followup", "quotation_follow_up", "UTILITY",
                  "Hello {{customer_name}}, your quotation {{quotation_number}} is still available."),
                 ("restock", "back_in_stock", "MARKETING",
                  "Hello {{customer_name}}, good news: {{product_name}} is available again at "
                  "{{business_name}}."))
_STARTER_ACCOUNT = "1" + "0" * 13 + "1"


def _give_pending_channel_an_account(page, base_url: str) -> None:
    """Starter templates live on a WhatsApp account: give the fake pending channel an account id
    through the platform-admin form (disposable database only). Idempotent."""
    page.goto(f"{base_url}/tenants/{TEST_BAKERY}/whatsapp", wait_until="networkidle")
    field = page.locator("details form input[name=waba_id]").first
    if not field.count() or field.input_value():
        return
    page.locator("details > summary").first.click()
    field.fill(_STARTER_ACCOUNT)
    with page.expect_navigation(wait_until="networkidle"):
        field.locator("xpath=ancestor::form").locator("button[type=submit]").click()


def _seed_starter_state(state: str) -> None:
    """Put the seeded Test Bakery's two starter templates in ``state`` (missing, waiting for Meta
    or ready) as the application role for that one tenant. Nothing is deleted: "missing" archives
    the rows, and no automation is ever switched on. Loopback databases only."""
    import hashlib

    import psycopg

    url = os.environ.get("SAAS_DATABASE_URL", "")
    if (urlsplit(url).hostname or "") not in LOOPBACK_HOSTS:
        raise SystemExit("Refusing to seed templates: SAAS_DATABASE_URL is not a loopback database.")
    with psycopg.connect(url) as conn:
        conn.execute("select set_config('app.tenant_id', %s, true)", (TEST_BAKERY,))
        channel = conn.execute(
            "select id from public.tenant_channels where tenant_id = app.current_tenant_id() "
            "and waba_id ~ '^[0-9]+$' order by created_at limit 1").fetchone()
        if channel is None:
            return
        for kind, name, category, body in _STARTER_ROWS:
            conn.execute(
                "update public.messaging_automations set template_id = null where kind = %s "
                "and tenant_id = app.current_tenant_id()", (kind,))
            if state == "missing":
                conn.execute("update public.whatsapp_templates set status = 'archived_local' "
                             "where tenant_id = app.current_tenant_id() and name = %s "
                             "and status <> 'archived_local'", (name,))
                continue
            row = conn.execute(
                "select id from public.whatsapp_templates where tenant_id = app.current_tenant_id() "
                "and channel_id = %s and name = %s and language = 'en' order by created_at desc",
                (channel[0], name)).fetchone()  # an archived row (from "missing") is reused
            digest = hashlib.sha256(name.encode()).hexdigest()
            meta_id = "91" + "0" * 8 + ("1" if kind == "restock" else "2")
            if row is None:
                row = conn.execute(
                    "insert into public.whatsapp_templates (tenant_id, channel_id, name, language, "
                    "category, body_text, variables, status, meta_template_id, meta_status, "
                    "content_hash) values (app.current_tenant_id(), %s, %s, 'en', %s, %s, '[]'::jsonb, "
                    "'pending', %s, 'PENDING', %s) returning id",
                    (channel[0], name, category, body, meta_id, digest)).fetchone()
            ready = state == "ready"
            conn.execute(
                "update public.whatsapp_templates set status = %s, meta_status = %s, meta_category = %s "
                "where id = %s", ("approved" if ready else "pending", "APPROVED" if ready else "PENDING",
                                  category if ready else None, row[0]))
            if ready:
                conn.execute(
                    "insert into public.messaging_automations (tenant_id, kind, template_id) values "
                    "(app.current_tenant_id(), %s, %s) on conflict (tenant_id, kind) do update "
                    "set template_id = excluded.template_id", (kind, row[0]))


def _seed_starter_notice() -> None:
    """A signup that reached 'ready' and had both templates submitted at the end (the notice)."""
    import psycopg

    url = os.environ.get("SAAS_DATABASE_URL", "")
    if (urlsplit(url).hostname or "") not in LOOPBACK_HOSTS:
        raise SystemExit("Refusing to seed a signup: SAAS_DATABASE_URL is not a loopback database.")
    with psycopg.connect(url) as conn:
        conn.execute("select set_config('app.tenant_id', %s, true)", (TEST_BAKERY,))
        user = conn.execute("select user_id from public.tenant_users where tenant_id = "
                            "app.current_tenant_id() and role = 'owner' limit 1").fetchone()
        session = conn.execute(
            "insert into public.whatsapp_signup_sessions (tenant_id, started_by, state_hash, expires_at, "
            "status, completed_at) values (app.current_tenant_id(), %s, %s, now() + interval '1 hour', "
            "'ready', now()) returning id", (user[0] if user else None, uuid.uuid4().hex * 2)).fetchone()
        conn.execute(
            "insert into public.audit_log (tenant_id, actor_type, action, entity_type, entity_id, metadata) "
            "values (app.current_tenant_id(), 'system', 'whatsapp_signup.starter_templates', "
            "'whatsapp_signup_session', %s, %s::jsonb)",
            (str(session[0]), json.dumps({"submitted": ["quotation_followup", "restock"], "failed": []})))


def _enable_bookings(page, base_url: str) -> None:
    """Switch Bookings on (hybrid model) for the seeded Test Bakery so the business screens exist.

    Phase 4b-3: the platform-admin form no longer turns bookings on for a business that does not use
    Bot Studio versions (the booking evaluation has to pass first), so the disposable CI database is
    updated directly as the application role for that one tenant. The admin Bookings page is still
    opened, so its readiness panel and rules summary are captured. Idempotent."""
    import psycopg

    url = os.environ.get("SAAS_DATABASE_URL", "")
    host = urlsplit(url).hostname or ""
    if host not in LOOPBACK_HOSTS:
        raise SystemExit("Refusing to switch bookings on: SAAS_DATABASE_URL is not a loopback database.")
    _set_bookings_flag(True)
    page.goto(f"{base_url}/tenants/{TEST_BAKERY}/bookings", wait_until="networkidle")


def _set_bookings_flag(enabled: bool) -> None:
    """Set ``bookings.enabled`` (hybrid model) for the seeded Test Bakery in the disposable CI
    database; nothing is deleted. Loopback databases only."""
    import psycopg

    url = os.environ.get("SAAS_DATABASE_URL", "")
    host = urlsplit(url).hostname or ""
    if host not in LOOPBACK_HOSTS:
        raise SystemExit("Refusing to change bookings: SAAS_DATABASE_URL is not a loopback database.")
    with psycopg.connect(url) as conn:
        conn.execute("select set_config('app.tenant_id', %s, true)", (TEST_BAKERY,))
        conn.execute(
            "update public.tenant_settings set configuration = configuration "
            "|| jsonb_build_object('business_model', 'hybrid') "
            "|| jsonb_build_object('bookings', coalesce(configuration->'bookings', '{}'::jsonb) "
            "|| jsonb_build_object('enabled', %s::boolean)) where tenant_id = app.current_tenant_id()",
            (enabled,))


def _seed_bookings(page, base_url: str) -> tuple[Page, ...]:
    """Add one service, one specialist, weekly hours and one time-off entry to Test Bakery (once)
    and return the detail pages built from their real ids. Signed in as the business owner."""
    root = f"{base_url}{OWNER_T}/bookings"

    def first_link(listing: str, fragment: str) -> str | None:
        page.goto(f"{root}/{listing}", wait_until="networkidle")
        link = page.locator(f"a[href*='/bookings/{fragment}/']:not([href$='/new'])").first
        return link.get_attribute("href") if link.count() else None

    def create(path: str, fields: dict[str, str]) -> None:
        page.goto(f"{root}/{path}", wait_until="networkidle")
        for name, value in fields.items():
            page.fill(f"form.card input[name={name}]", value)
        with page.expect_navigation(wait_until="networkidle"):
            page.click("form.card button[type=submit]")

    service = first_link("services", "services")
    if not service:
        create("services/new", {"name": "UI Check Cut", "duration_minutes": "45", "price": "1500"})
        service = first_link("services", "services")
    staff = first_link("team", "team")
    if not staff:
        create("team/new", {"display_name": "UI Check Sam", "wa_number": "+254700000098"})
        staff = first_link("team", "team")
    pages: list[Page] = []
    if service:
        # Assign the specialist once, so the service page shows the ticked (removable) state.
        page.goto(f"{base_url}{service}", wait_until="networkidle")
        if staff and page.locator("input[name=assign]:not(:checked)").count():
            page.locator("input[name=assign]:not(:checked)").first.check()
            with page.expect_navigation(wait_until="networkidle"):
                page.click("form[action$='/staff'] button[type=submit]")
        pages.append(Page("biz_bookings_service", service))
    if service and staff:
        # Studio Bookings section once the business is set up: readiness lines and the rules summary.
        pages.append(Page("business_bookings_switch_ready", f"/tenants/{TEST_BAKERY}/bookings"))
    if staff:
        page.goto(f"{base_url}{staff}", wait_until="networkidle")
        if not page.locator("input[name=start_1][value]:not([value=''])").count():
            page.fill("input[name=start_1]", "09:00")
            page.fill("input[name=end_1]", "17:00")
            with page.expect_navigation(wait_until="networkidle"):
                page.click("form[action$='/hours'] button[type=submit]")
        if not page.locator("a[href*='/bookings/time-off/']").count():
            page.fill("form[action$='/time-off'] input[name=start_date]", "2030-01-15")
            page.check("form[action$='/time-off'] input[name=all_day]")
            with page.expect_navigation(wait_until="networkidle"):
                page.click("form[action$='/time-off'] button[type=submit]")
        pages.append(Page("biz_bookings_staff", staff))
        entry = page.locator("a[href*='/bookings/time-off/']").first
        if entry.count():
            href = entry.get_attribute("href")
            pages.append(Page("biz_bookings_time_off", href))
            # The confirmation step is a normal page (nothing is removed by opening it).
            pages.append(Page("biz_bookings_time_off_remove", f"{href}/remove"))
    if service and staff:
        pages.extend(_seed_calendar(page, base_url, service.rsplit("/", 1)[1]))
    return tuple(pages)


#: Fictional chats for the seeded Test Bakery (only +2547000000xx numbers). Idempotent.
_CHAT_SEED = (
    ("254700000021", "Amina Test", "ai_active", False, "open", (
        (180, "in", "customer", "Hi! Do you have a chocolate cake for Saturday?", None, None),
        (178, "out", "assistant", "Yes, we do. A 1 kg chocolate cake is KES 2,800. Shall I put one aside?", "read", None),
        (176, "in", "customer", "Yes please. Can it be delivered to Westlands?", None, None),
        (175, "out", "assistant", "Delivery to Westlands is KES 300. What time should it arrive?", "delivered", None),
        (12, "in", "customer", "Around 2pm please", None, None),
        (11, "in", "customer", "And can you write 'Happy birthday Wanjiru' on it?", None, None),
    )),
    ("254700000022", "Brian Test", "paused", True, "open", (
        (1500, "in", "customer", "Is my order ready? I need to speak to a person.", None, None),
    )),
    ("254700000023", None, "human", False, "open", (
        (3000, "in", "customer", "Hello, I would like to change my order", None, None),
        (2990, "out", "staff", "Hi! Of course. What would you like to change?", "delivered", None),
        (2900, "in", "customer", "Please make it 12 cupcakes instead of 6", None, None),
        (2880, "out", "system", "Reminder: your order is ready for collection tomorrow.", "sent", None),
        (2870, "out", "staff", "Noted, thank you.", "failed", "Message undeliverable (test)"),
    )),
    ("254700000024", "Chidi Test", "ai_active", False, "closed", (
        (4400, "in", "customer", "Thanks, received it.", None, None),
    )),
    ("254700000025", "Old Customer Test", "ai_active", False, "archived", (
        (9000, "in", "customer", "Thank you!", None, None),
    )),
)


def _seed_chats(owner_t: str = TEST_BAKERY) -> dict[str, str]:
    """Add the fictional chats above to the disposable Test Bakery database, as the application
    role for that one tenant (RLS applies). Returns {wa_id: conversation id}. Safe to repeat."""
    import psycopg

    url = os.environ.get("SAAS_DATABASE_URL", "")
    if (urlsplit(url).hostname or "") not in LOOPBACK_HOSTS:
        raise SystemExit("Refusing to seed chats: SAAS_DATABASE_URL is not a loopback database.")
    ids: dict[str, str] = {}
    with psycopg.connect(url) as conn:
        conn.execute("select set_config('app.tenant_id', %s, true)", (owner_t,))
        channel = conn.execute(
            "select id from public.tenant_channels where tenant_id = app.current_tenant_id() "
            "order by created_at limit 1").fetchone()[0]
        for wa_id, name, mode, attention, status, messages in _CHAT_SEED:
            customer = conn.execute(
                "select id from public.customers where tenant_id = app.current_tenant_id() and wa_id = %s",
                (wa_id,)).fetchone()
            if customer:
                row = conn.execute("select id from public.conversations where customer_id = %s", (customer[0],)).fetchone()
                ids[wa_id] = str(row[0])
                continue
            customer_id = conn.execute(
                "insert into public.customers (tenant_id, wa_id, name) values (app.current_tenant_id(), %s, %s) returning id",
                (wa_id, name)).fetchone()[0]
            conversation_id = conn.execute(
                "insert into public.conversations (tenant_id, customer_id, channel_id, status, ai_mode, needs_attention, last_message_at) "
                "values (app.current_tenant_id(), %s, %s, %s, %s, %s, now() - make_interval(mins => %s)) returning id",
                (customer_id, channel, status, mode, attention, min(m[0] for m in messages))).fetchone()[0]
            for minutes_ago, direction, sender, text, delivery, error in messages:
                inbound = direction == "in"
                provider_id = None if inbound or delivery == "failed" else f"wamid.uicheck-{uuid.uuid4().hex[:12]}"
                conn.execute(
                    "insert into public.messages (tenant_id, channel_id, conversation_id, direction, sender_type, "
                    "provider_message_id, message_type, body_text, received_at, delivery_status, error_message) "
                    "values (app.current_tenant_id(), %s, %s, %s, %s, %s, 'text', %s, now() - make_interval(mins => %s), %s, %s)",
                    (channel, conversation_id, "inbound" if inbound else "outbound", sender,
                     provider_id or (f"wamid.uicheck-in-{uuid.uuid4().hex[:12]}" if inbound else None),
                     text, minutes_ago, delivery, error))
            if mode == "human":
                conn.execute(
                    "insert into public.conversation_control_events (tenant_id, conversation_id, actor_type, event_type, "
                    "previous_mode, new_mode) values (app.current_tenant_id(), %s, 'system', 'human_takeover', 'ai_active', 'human')",
                    (conversation_id,))
            ids[wa_id] = str(conversation_id)
        _seed_attention_items(conn, ids.get("254700000022"))
    return ids


def _seed_attention_items(conn, conversation_id: str | None) -> None:
    """T1104: a new order, a part that is not available and a request for a person on Brian's chat,
    so the attention cards, the "+2" list label and the Needs you count can be captured. Fictional
    text only; idempotent (a request with the same dedupe key is not added twice)."""
    if not conversation_id:
        return
    customer = conn.execute(
        "select cu.id, cu.wa_id from public.conversations c join public.customers cu on cu.id = c.customer_id "
        "where c.id = %s", (conversation_id,)).fetchone()
    rows = (
        ("uicheck-t1104-person", "customer_request", "Wants to talk to staff", {}),
        ("uicheck-t1104-order", "custom_order", "New order ORD-0002",
         {"source": "quote_order", "order_number": "ORD-0002", "total": "KES 2,900"}),
        ("uicheck-t1104-part", "unavailable_variant", "Part not available: Honda Fit bumper",
         {"source": "part_alert", "parts": "Honda Fit bumper", "part_keys": ["uicheck:honda-fit-bumper"]}),
    )
    for dedupe, reason, product, details in rows:
        if conn.execute("select 1 from public.handover_requests where tenant_id = app.current_tenant_id() "
                        "and dedupe_key = %s", (dedupe,)).fetchone():
            continue
        conn.execute(
            "insert into public.handover_requests (tenant_id, customer_id, conversation_id, wa_id, "
            "requested_product, product_key, details, reason, status, dedupe_key) values "
            "(app.current_tenant_id(), %s, %s, %s, %s, %s, %s::jsonb, %s, 'notified', %s)",
            (customer[0], conversation_id, customer[1], product, product.lower(), json.dumps(details),
             reason, dedupe))


def _use_plan(code: str) -> str | None:
    """Put the seeded Test Bakery on the plan ``code`` (as the application role, for that one
    tenant) and return the plan code it was on. Also makes sure the soft-limit notice has
    something to show (850 of Starter's 1,000 AI replies this month; counted once per key)."""
    import psycopg

    url = os.environ.get("SAAS_DATABASE_URL", "")
    if (urlsplit(url).hostname or "") not in LOOPBACK_HOSTS:
        raise SystemExit("Refusing to change a plan: SAAS_DATABASE_URL is not a loopback database.")
    with psycopg.connect(url) as conn:
        conn.execute("select set_config('app.tenant_id', %s, true)", (TEST_BAKERY,))
        row = conn.execute(
            "select p.code from public.subscriptions s join public.plans p on p.id = s.plan_id "
            "where s.tenant_id = app.current_tenant_id() "
            "and s.status in ('trial', 'active', 'past_due', 'suspended')").fetchone()
        conn.execute(
            "update public.subscriptions set plan_id = (select id from public.plans where code = %s) "
            "where tenant_id = app.current_tenant_id() "
            "and status in ('trial', 'active', 'past_due', 'suspended')", (code,))
        conn.execute(
            "insert into public.tenant_usage_events (tenant_id, metric, period, event_key, qty) "
            "values (app.current_tenant_id(), 'ai_replies', to_char(now() at time zone "
            "coalesce((select timezone from public.tenant_settings where tenant_id = "
            "app.current_tenant_id()), 'Africa/Nairobi'), 'YYYY-MM'), 'uicheck-ai-replies', 850) "
            "on conflict (tenant_id, metric, event_key) do nothing")
    return row[0] if row else None


def _pause_ai(on: bool) -> None:
    """T1048: push the seeded Test Bakery past 150% of Starter's AI replies (850 + 700 = 1,550 of
    a 1,500 pause point) so the tenant ``paused`` banner, the Usage card and the admin extra-replies
    form can be captured; ``on=False`` removes exactly what this added (loopback database only)."""
    import psycopg

    url = os.environ.get("SAAS_DATABASE_URL", "")
    if (urlsplit(url).hostname or "") not in LOOPBACK_HOSTS:
        raise SystemExit("Refusing to change usage: SAAS_DATABASE_URL is not a loopback database.")
    if on:
        with psycopg.connect(url) as conn:
            conn.execute("select set_config('app.tenant_id', %s, true)", (TEST_BAKERY,))
            conn.execute(
                "insert into public.tenant_usage_events (tenant_id, metric, period, event_key, qty) "
                "values (app.current_tenant_id(), 'ai_replies', to_char(now() at time zone "
                "coalesce((select timezone from public.tenant_settings where tenant_id = "
                "app.current_tenant_id()), 'Africa/Nairobi'), 'YYYY-MM'), 'uicheck-ai-paused', 700) "
                "on conflict (tenant_id, metric, event_key) do nothing")
    else:
        # The application role cannot delete usage rows (by design), so the throwaway CI database's
        # own setup login removes exactly the one row added above. Loopback only.
        # No built-in login: CI sets UI_SETUP_DATABASE_URL (password via PGPASSWORD).
        setup = os.environ.get("UI_SETUP_DATABASE_URL", "")
        if not setup:
            raise SystemExit("Refusing to clean up usage: UI_SETUP_DATABASE_URL is not set.")
        if (urlsplit(setup).hostname or "") not in LOOPBACK_HOSTS:
            raise SystemExit("Refusing to clean up usage: UI_SETUP_DATABASE_URL is not a loopback database.")
        try:
            with psycopg.connect(setup) as conn:
                conn.execute("delete from public.tenant_usage_events where tenant_id = %s "
                             "and event_key = 'uicheck-ai-paused'", (TEST_BAKERY,))
        except psycopg.Error as error:
            print(f"warning: could not remove the paused-AI usage row ({type(error).__name__})", flush=True)


def _extra_usage(on: bool, metric: str, qty: int, key: str) -> None:
    """T1049: add (or remove) one fictional usage row for the seeded Test Bakery so the 150% screens
    can be captured. Same loopback-only rules and cleanup login as ``_pause_ai``."""
    import psycopg

    url = os.environ.get("SAAS_DATABASE_URL", "")
    if (urlsplit(url).hostname or "") not in LOOPBACK_HOSTS:
        raise SystemExit("Refusing to change usage: SAAS_DATABASE_URL is not a loopback database.")
    if on:
        with psycopg.connect(url) as conn:
            conn.execute("select set_config('app.tenant_id', %s, true)", (TEST_BAKERY,))
            conn.execute(
                "insert into public.tenant_usage_events (tenant_id, metric, period, event_key, qty) "
                "values (app.current_tenant_id(), %s, to_char(now() at time zone "
                "coalesce((select timezone from public.tenant_settings where tenant_id = "
                "app.current_tenant_id()), 'Africa/Nairobi'), 'YYYY-MM'), %s, %s) "
                "on conflict (tenant_id, metric, event_key) do nothing", (metric, key, qty))
        return
    setup = os.environ.get("UI_SETUP_DATABASE_URL", "")
    if not setup:
        raise SystemExit("Refusing to clean up usage: UI_SETUP_DATABASE_URL is not set.")
    if (urlsplit(setup).hostname or "") not in LOOPBACK_HOSTS:
        raise SystemExit("Refusing to clean up usage: UI_SETUP_DATABASE_URL is not a loopback database.")
    try:
        with psycopg.connect(setup) as conn:
            conn.execute("delete from public.tenant_usage_events where tenant_id = %s and event_key = %s",
                         (TEST_BAKERY, key))
    except psycopg.Error as error:
        print(f"warning: could not remove the {key} usage row ({type(error).__name__})", flush=True)


def _chat_pages() -> tuple[Page, ...]:
    """Conversation screens built from the seeded chats (real ids)."""
    ids = _seed_chats()
    amina, brian, third = ids["254700000021"], ids["254700000022"], ids["254700000023"]
    return (
        Page("biz_chat_conversation", f"{OWNER_T}/inbox/{amina}"),
        Page("biz_chat_info_panel", f"{OWNER_T}/inbox/{amina}", click="[data-info-toggle]"),
        Page("biz_chat_needs_attention", f"{OWNER_T}/inbox/{brian}"),
        # T1104: three open items on one chat (a request for a person, a new order, a missing part).
        # They are in the Customer info panel; the chat itself stays clear.
        Page("biz_chat_attention_panel", f"{OWNER_T}/inbox/{brian}", click="[data-info-toggle]"),
        Page("biz_chat_resume_confirm", f"{OWNER_T}/inbox/{third}", click=".resume-ai-button"),
        Page("biz_chats_needs_you_labels", f"{OWNER_T}/inbox?view=needs_you"),
        Page("biz_chat_human_with_failure", f"{OWNER_T}/inbox/{third}"),
        Page("biz_chats_archived", f"{OWNER_T}/inbox?status=archived"),
    )


def _next_monday() -> str:
    """The Monday at least a week away (the seeded specialist works Mondays 09:00-17:00)."""
    day = date.today() + timedelta(days=7)
    return (day + timedelta(days=(7 - day.weekday()) % 7)).isoformat()


def _seed_calendar(page, base_url: str, service_id: str) -> list[Page]:
    """Take three fictional bookings on one Monday through the real form (once), then return the
    calendar (busy day and week), list, detail and new-booking-with-slots pages for it."""
    root = f"{base_url}{OWNER_T}/bookings"
    day = _next_monday()
    page.goto(f"{root}/list?from={day}&to={day}", wait_until="networkidle")
    detail = None
    links = page.locator("table a[href*='/bookings/']")
    if not links.count():
        for index, name in ((0, "Amina Test"), (2, "Brian Test"), (5, "Chidi Test")):
            page.goto(f"{root}/new", wait_until="networkidle")
            page.select_option("select[name=service_id]", service_id)
            page.fill("input[name=date]", day)
            with page.expect_navigation(wait_until="networkidle"):
                page.click("button[name=action][value=show]")
            page.fill("input[name=new_name]", name)
            with page.expect_navigation(wait_until="networkidle"):
                page.locator("button.slot").nth(index).click()
            detail = urlsplit(page.url).path
        page.goto(f"{root}/list?from={day}&to={day}", wait_until="networkidle")
    if detail is None:
        detail = page.locator("table a[href*='/bookings/']").first.get_attribute("href")
    pages = [
        Page("biz_bookings_calendar_day", f"{OWNER_T}/bookings?date={day}"),
        Page("biz_bookings_calendar_week", f"{OWNER_T}/bookings?view=week&date={day}"),
        Page("biz_bookings_list_day", f"{OWNER_T}/bookings/list?from={day}&to={day}"),
        Page("biz_bookings_insights_day", f"{OWNER_T}/bookings/analytics?range=custom&from={day}&to={day}"),
        Page("biz_bookings_new_slots", f"{OWNER_T}/bookings/new?service_id={service_id}&date={day}"),
    ]
    if detail:
        pages += [Page("biz_bookings_detail", detail),
                  Page("biz_bookings_cancel", f"{detail}/cancel"),
                  Page("biz_bookings_reschedule", f"{detail}/reschedule?date={day}")]
    return pages


def _check_drawer(page, base_url: str, viewport: str) -> Result:
    """Chat workspace: the More button (rail on tablet, tab bar on phones) opens the menu panel
    and Escape closes it again."""
    result = Result(Page("more_menu_toggle", f"/t/{TEST_BAKERY}/inbox"), viewport)
    page.goto(f"{base_url}{result.page.path}", wait_until="networkidle")
    sidebar = page.locator("#sidebar")
    opener = page.locator("[data-nav-open]").locator("visible=true").first
    opener.click()
    page.wait_for_timeout(350)
    box = sidebar.bounding_box()
    if not box or box["x"] < -1 or not sidebar.is_visible():
        result.problems.append("More button did not open the menu")
    if opener.get_attribute("aria-expanded") != "true":
        result.problems.append("More button aria-expanded is not true while open")
    page.keyboard.press("Escape")
    page.wait_for_timeout(350)
    if page.evaluate("() => document.documentElement.classList.contains('nav-open')"):
        result.problems.append("Escape did not close the More menu")
    return result


def _check_catalogue_workspace(page, base_url: str, viewport: str) -> Result:
    """The catalogue workspace's JavaScript, end to end on the disposable database.

    Add a product with options (including "Add another option" up to its limit), server-side
    search with its empty state, bulk selection and Hide, the delete dialog (cancel keeps
    the product, confirm deletes it), Restore, then deleting every product at once (the
    dialog must ask for the count typed) and "Restore all", and finally removing the test
    products again.
    """
    base = f"/tenants/{TEST_BAKERY}/catalogue"
    result = Result(Page("catalogue_workspace", base), viewport)
    problems = result.problems
    name = f"UI Check Cake {viewport}"

    def flash() -> str:
        return " ".join(page.locator(".flash").all_inner_texts())

    def submit(target) -> None:
        """Click something that submits a form and wait for the next page."""
        with page.expect_navigation(wait_until="networkidle"):
            if isinstance(target, str):
                page.click(target)
            else:
                target.click()

    def card(title: str | None = None):
        return page.locator("[data-cw-product]", has=page.locator("h3", has_text=title or name))

    def confirm_dialog() -> None:
        """Confirm the open delete dialog, typing the count when it asks for one."""
        box = page.locator("[data-cw-count-box]")
        if box.is_visible():
            page.fill("[data-cw-count-input]", page.locator("[data-cw-count-target]").inner_text())
        submit("[data-cw-dialog-ok]")

    def open_edit(title: str | None = None):
        """The edit form is rendered for one product at a time (``?open=``): follow its link."""
        if card(title).first.locator("button[data-confirm=product]").count() == 0:
            with page.expect_navigation(wait_until="networkidle"):
                card(title).first.locator("a", has_text="Edit").click()
        return card(title).first

    def delete_one(title: str) -> None:
        open_edit(title).locator("button[data-confirm=product]").click()
        confirm_dialog()

    pie = f"UI Check Pie {viewport}"

    page.goto(f"{base_url}{base}", wait_until="networkidle")
    for title in (name, pie):  # leftovers from an earlier run
        while card(title).count():
            delete_one(title)

    page.click("[data-cw-open-add]")
    add = page.locator("#add-product")
    button = add.locator("[data-cw-add-row]")
    while not button.is_disabled() and add.locator("[data-cw-new-row]").count() < 40:
        button.click()
    if add.locator("[data-cw-new-row]").count() != 30:
        problems.append("Add another option did not stop at 30 rows")
    add.locator("input[name=name]").fill(name)
    for n, (option, price) in enumerate((("1 kg – Fondant", "4000"), ("1 kg – Whipping Cream", "2500"))):
        add.locator(f"input[name='new.{n}.name']").fill(option)
        add.locator(f"input[name='new.{n}.price']").fill(price)
    submit(add.locator("button[type=submit]"))
    if "Product added" not in flash() or card().count() != 1:
        problems.append(f"adding a product failed: {flash()!r}")
        return result

    # Search runs on the server over the whole catalogue (the form is a plain GET).
    page.fill("[data-cw-q]", name.lower())
    page.press("[data-cw-q]", "Enter")
    page.wait_for_load_state("networkidle")
    if page.locator("[data-cw-product]").count() != 1:
        problems.append("search did not narrow the list to the new product")
    page.fill("[data-cw-q]", "zz-no-such-product")
    page.press("[data-cw-q]", "Enter")
    page.wait_for_load_state("networkidle")
    if page.locator("[data-cw-product]").count() or not page.locator("[data-cw-empty]").is_visible():
        problems.append("search with no match did not show the empty state")
    page.fill("[data-cw-q]", name.lower())
    page.press("[data-cw-q]", "Enter")
    page.wait_for_load_state("networkidle")

    card().locator("[data-cw-pick]").check()
    if page.locator("[data-cw-selected]").inner_text().strip() != "1 selected":
        problems.append("bulk selection count is wrong")
    submit("[data-cw-bulk] button[value=hide]")
    if "hidden from customers" not in flash():
        problems.append(f"bulk Hide failed: {flash()!r}")

    open_edit().locator("button[data-confirm=product]").click()
    if not page.locator("#cw-confirm").evaluate("d => d.open"):
        problems.append("delete did not open the confirmation dialog")
    page.keyboard.press("Escape")
    page.wait_for_timeout(300)
    page.reload(wait_until="networkidle")
    if card().count() != 1:
        problems.append("cancelling the dialog still deleted the product")

    open_edit().locator("button[data-confirm=product]").click()
    confirm_dialog()
    if "Deleted" not in flash() or card().count():
        problems.append(f"confirming the dialog did not delete the product: {flash()!r}")
    restore = page.locator(".cw-deleted-list li", has_text=name).locator("button", has_text="Restore")
    if restore.count() == 0:  # newest first; earlier runs may have left older entries
        problems.append("the deleted product is not offered under Recently deleted")
    else:
        submit(restore.first)
        if "Restored" not in flash() or card().count() != 1:
            problems.append(f"Restore failed: {flash()!r}")
    # Delete everything at once: the dialog must ask for the count, then Restore all.
    page.click("[data-cw-open-add]")
    add.locator("input[name=name]").fill(pie)
    add.locator("input[name='new.0.name']").fill("Slice")
    add.locator("input[name='new.0.price']").fill("300")
    submit(add.locator("button[type=submit]"))
    total = page.locator("[data-cw-product]").count()
    page.check("[data-cw-select-all]")
    page.click("[data-cw-bulk] button[value=delete]")
    target = page.locator("[data-cw-count-target]")
    ok = page.locator("[data-cw-dialog-ok]")
    if not page.locator("[data-cw-count-box]").is_visible() or target.inner_text() != str(total):
        problems.append("deleting every product did not ask for the count to be typed")
    else:
        if not ok.is_disabled():
            problems.append("Delete was enabled before the count was typed")
        page.fill("[data-cw-count-input]", str(total + 1))
        if not ok.is_disabled():
            problems.append("Delete was enabled with the wrong count typed")
        page.fill("[data-cw-count-input]", str(total))
        if ok.is_disabled():
            problems.append("Delete stayed disabled with the right count typed")
    if ok.is_disabled():
        page.keyboard.press("Escape")
    else:
        submit(ok)
        if f"Deleted {total} products" not in flash() or page.locator("[data-cw-product]").count():
            problems.append(f"deleting every product failed: {flash()!r}")
        restore_all = page.locator(".cw-deleted-group button", has_text=f"Restore all {total}")
        if restore_all.count() == 0:
            problems.append("the bulk delete is not offered as one Restore all entry")
        else:
            submit(restore_all.first)
            if (f"Restored {total} products" not in flash()
                    or page.locator("[data-cw-product]").count() != total):
                problems.append(f"Restore all failed: {flash()!r}")
    if page.evaluate("document.documentElement.scrollWidth > innerWidth + 1"):
        problems.append("catalogue workspace scrolls sideways")

    # Leave the disposable database as it was.
    for title in (name, pie):
        while card(title).count():
            delete_one(title)
    return result


def _check_prospect_audit(page, base_url: str, viewport: str, out_dir: Path) -> list[Result]:
    """T1039: the prospect audit reports, driven like a person would.

    Each of the two "Try with sample data" buttons, and a real multi-file upload of the committed
    fictitious 10-chat export (file chooser, consent box, submit), must answer 200 with the data
    note and recommendation visible, no console error, and (below desktop) no horizontal scroll.
    Desktop also captures the print layout (print CSS). Nothing is saved by the page."""
    sample_dir = Path(__file__).resolve().parent.parent / "saas" / "chat_audit_data" / "mama_njeri_cakes"
    results: list[Result] = []
    origin = urlsplit(base_url).netloc

    def capture(name: str, action) -> None:
        result = Result(Page(name, "/prospect-audit"), viewport)
        events: list[str] = []
        answers: list[int] = []

        def on_console(msg):
            if msg.type == "error":
                events.append(f"console error: {msg.text[:300]}")

        def on_response(response):
            if urlsplit(response.url).netloc == origin:
                if response.request.method == "POST" and response.url.endswith("/prospect-audit"):
                    answers.append(response.status)
                elif response.status >= 400:
                    events.append(f"HTTP {response.status} for {urlsplit(response.url).path}")

        page.on("console", on_console)
        page.on("pageerror", lambda e: events.append(f"JavaScript error: {str(e)[:300]}"))
        page.on("response", on_response)
        try:
            page.goto(f"{base_url}/prospect-audit", wait_until="networkidle")
            with page.expect_navigation(wait_until="networkidle"):
                action()
            if answers != [200]:
                result.problems.append(f"report answered {answers}, expected [200]")
            for selector in ("[data-data-note]", "[data-recommendation]", "[data-heat]"):
                if page.locator(selector).count() != 1:
                    result.problems.append(f"report is missing {selector}")
            if viewport != "desktop":
                overflow = page.evaluate("() => document.documentElement.scrollWidth - window.innerWidth")
                if overflow > 1:
                    result.problems.append(f"wider than the phone screen by {overflow}px")
            (out_dir / viewport).mkdir(parents=True, exist_ok=True)
            page.screenshot(path=str(out_dir / viewport / f"{name}.png"), full_page=True)
            result.file = f"{viewport}/{name}.png"
            if viewport == "desktop":
                page.emulate_media(media="print")
                page.screenshot(path=str(out_dir / viewport / f"{name}_print.png"), full_page=True)
                if page.locator("#sidebar").is_visible():
                    result.problems.append("the sidebar is still visible in the print layout")
                page.emulate_media(media="screen")
        except PlaywrightError as error:
            result.problems.append(f"could not run: {str(error).splitlines()[0]}")
        finally:
            page.remove_listener("console", on_console)
            page.remove_listener("response", on_response)
        for event in dict.fromkeys(events):
            result.problems.append(event)
        results.append(result)

    capture("prospect_audit_sample_upload", lambda: page.click("[data-sample=upload]"))
    capture("prospect_audit_sample_history", lambda: page.click("[data-sample=history]"))

    def real_upload() -> None:
        page.set_input_files("input[name=chats]", [str(p) for p in sorted(sample_dir.glob("*.txt"))])
        page.fill("input[name=chats_per_month]", "300")
        page.check("input[name=consent]")
        page.click("[data-upload-form] button[type=submit]:not([name=sample])")

    capture("prospect_audit_uploaded", real_upload)
    return results


def _seed_history_import(state: str = "complete") -> None:
    """Show a chat-history import record for the seeded Test Bakery channel in the disposable CI
    database (the app role may insert and update, never delete). Fictitious figures; loopback
    databases only. ``state``: ``complete`` (synced fine), ``sync_failed`` (the chat-history sync
    request failed) or ``disconnected`` (Meta reported PARTNER_REMOVED, PRIMARY_INACTIVITY)."""
    import psycopg

    url = os.environ.get("SAAS_DATABASE_URL", "")
    if (urlsplit(url).hostname or "") not in LOOPBACK_HOSTS:
        raise SystemExit("Refusing to seed an import record: SAAS_DATABASE_URL is not a loopback database.")
    failed = state == "sync_failed"
    gone = state == "disconnected"
    with psycopg.connect(url) as conn:
        conn.execute("select set_config('app.tenant_id', %s, true)", (TEST_BAKERY,))
        conn.execute(
            "insert into public.whatsapp_history_imports (tenant_id, channel_id, status, chunks_received, "
            "message_count, first_message_at, last_message_at, contacts_sync_status, "
            "contacts_sync_request_id, history_sync_status, history_sync_error, disconnected_at, "
            "disconnect_event, disconnect_reason, disconnect_initiated_by) "
            "select tenant_id, id, %(status)s, 4, 1280, now() - interval '170 days', "
            "now() - interval '2 days', 'requested', 'ui-check-request', %(history)s, %(error)s, "
            "%(gone_at)s, %(event)s, %(reason)s, %(by)s from public.tenant_channels "
            "where tenant_id = app.current_tenant_id() order by created_at limit 1 "
            "on conflict (tenant_id, channel_id) do update set status = excluded.status, "
            "chunks_received = 4, message_count = 1280, first_message_at = excluded.first_message_at, "
            "last_message_at = excluded.last_message_at, "
            "contacts_sync_status = excluded.contacts_sync_status, "
            "contacts_sync_request_id = excluded.contacts_sync_request_id, "
            "history_sync_status = excluded.history_sync_status, "
            "history_sync_error = excluded.history_sync_error, "
            "disconnected_at = excluded.disconnected_at, disconnect_event = excluded.disconnect_event, "
            "disconnect_reason = excluded.disconnect_reason, "
            "disconnect_initiated_by = excluded.disconnect_initiated_by",
            {"status": "receiving" if failed else "complete",
             "history": "failed" if failed else "requested", "error": "meta:100" if failed else None,
             "gone_at": None, "event": "PARTNER_REMOVED" if gone else None,
             "reason": "PRIMARY_INACTIVITY" if gone else None, "by": "SYSTEM" if gone else None})
        if gone:
            conn.execute(
                "update public.whatsapp_history_imports set disconnected_at = now() "
                "where tenant_id = app.current_tenant_id()")


def _check_coexistence(page, viewport: str, email: str, password: str, out_dir: Path) -> list[Result]:
    """T1041: the connect page with WHATSAPP_COEXISTENCE_ENABLED on (a second in-process copy of the
    local dashboard on port 5056, with throwaway Meta/vault settings so the connect card renders;
    nothing contacts Meta). Captures the connect choice, the page with an import status, a failed
    sync request (T1043) and a disconnected (PARTNER_REMOVED) notice."""
    import base64
    import threading

    from werkzeug.serving import make_server

    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    import local_dev_server

    ui_ref = "ui-" + uuid.uuid4().hex[:8]
    extra = {
        "WHATSAPP_COEXISTENCE_ENABLED": "1", "META_APP_ID": str(10**15 + 1),
        "META_APP_SECRET": uuid.uuid4().hex, "META_ES_CONFIG_ID": str(2 * 10**15 + 2),
        "CHANNEL_CREDENTIAL_KEYS": json.dumps({ui_ref: base64.b64encode(os.urandom(32)).decode()}),
        "CHANNEL_CREDENTIAL_ACTIVE_KEY_REF": ui_ref,
    }
    saved = {key: os.environ.get(key) for key in extra}
    os.environ.update(extra)
    server = make_server("127.0.0.1", 5056, local_dev_server.build_local_dev_app(dict(os.environ)))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    results: list[Result] = []
    base = "http://127.0.0.1:5056"
    try:
        context = page.context.browser.new_context(viewport=VIEWPORTS[viewport], device_scale_factor=1)
        coex = context.new_page()
        _sign_in(coex, base, email, password, path="/t/login")
        for name, state, expected in (
                ("biz_whatsapp_coexistence_choice", None, None),
                ("biz_whatsapp_history_import_status", "complete", "Chat history import"),
                ("biz_whatsapp_sync_failure", "sync_failed", "Chat history sync could not be started"),
                ("biz_whatsapp_disconnected", "disconnected",
                 "WhatsApp is disconnected: Samma has stopped sending messages")):
            if state:
                _seed_history_import(state)
            result = _check(coex, base, Page(name, f"{OWNER_T}/whatsapp"), viewport, out_dir)
            body = coex.content()
            if "My number is on the WhatsApp Business app" not in body:
                result.problems.append("the Business app choice is not on the page")
            if expected and expected not in body:
                result.problems.append(f"{expected!r} is not on the page")
            results.append(result)
        context.close()
    finally:
        server.shutdown()
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
    return results


def main() -> int:
    base_url = _require_loopback(os.environ.get("UI_BASE_URL", "http://127.0.0.1:5055"))
    email = os.environ.get("LOCAL_DEV_EMAIL", "")
    password = os.environ.get("LOCAL_DEV_PASSWORD", "")
    if not email or not password:
        raise SystemExit("LOCAL_DEV_EMAIL and LOCAL_DEV_PASSWORD must be set.")
    out_dir = Path(os.environ.get("UI_SCREENSHOT_DIR", "ui-screenshots"))
    out_dir.mkdir(parents=True, exist_ok=True)

    results: list[Result] = []
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        try:
            for viewport, size in VIEWPORTS.items():
                context = browser.new_context(viewport=size, device_scale_factor=1)
                page = context.new_page()

                def run(target: Page) -> None:
                    result = _check(page, base_url, target, viewport, out_dir)
                    results.append(result)
                    status = "ok" if not result.problems else "; ".join(result.problems)
                    print(f"{viewport:7} {target.name:28} {status}", flush=True)

                for target in PUBLIC_PAGES:
                    run(target)
                _sign_in(page, base_url, email, password)
                if os.environ.get("UI_SEED_PENDING_CHANNEL", "1") != "0":
                    # base_url is forced to loopback by _require_loopback(); set
                    # UI_SEED_PENDING_CHANNEL=0 to skip creating the fake channel.
                    _ensure_pending_channel(page, base_url)
                    _give_pending_channel_an_account(page, base_url)
                _enable_bookings(page, base_url)
                for target in PAGES + ADMIN_EXTRA:
                    run(target)
                for audit in _check_prospect_audit(page, base_url, viewport, out_dir):
                    results.append(audit)
                    print(f"{viewport:7} {audit.page.name:28} "
                          f"{'; '.join(audit.problems) or 'ok'}", flush=True)
                for coex in _check_coexistence(page, viewport, email, password, out_dir):
                    results.append(coex)
                    print(f"{viewport:7} {coex.page.name:28} {'; '.join(coex.problems) or 'ok'}", flush=True)
                # _check_coexistence signs in on its own browser context; this one is still signed in.
                if viewport in ("desktop", "iphone"):
                    workspace = _check_catalogue_workspace(page, base_url, viewport)
                    results.append(workspace)
                    print(f"{viewport:7} {'catalogue_workspace':28} "
                          f"{'; '.join(workspace.problems) or 'ok'}", flush=True)
                # Business portal: the same local identity signs in there separately.
                _sign_in(page, base_url, email, password, path="/t/login")
                original_plan = _use_plan("growth")
                for target in BUSINESS_PAGES + _chat_pages() + _seed_bookings(page, base_url):
                    run(target)
                # T1033: a hybrid business with bookings switched OFF: setup stays open with the
                # "Bookings are off" banner and the readiness checklist; live pages show an empty state.
                _set_bookings_flag(False)
                try:
                    for target in BOOKINGS_OFF_PAGES:
                        run(target)
                finally:
                    _set_bookings_flag(True)
                # T1042: the Automations page with its starter templates missing, waiting for
                # Meta and ready (the owner's on/off switches are never touched), then the
                # connection page after a signup that submitted them.
                for starter_state in ("missing", "waiting", "ready"):
                    _seed_starter_state(starter_state)
                    run(Page(f"biz_automations_templates_{starter_state}", f"{OWNER_T}/automations",
                                 expect_path=f"{OWNER_T}/quotations"))
                if viewport == "desktop":
                    _seed_starter_notice()
                run(Page("biz_whatsapp_starter_notice", f"{OWNER_T}/whatsapp"))
                _use_plan("starter")
                for target in PLAN_PAGES:
                    run(target)
                _pause_ai(True)
                try:
                    for target in PLAN_PAUSED_PAGES:
                        run(target)
                    # The Samma admin session from the start of this run is still valid (the tenant
                    # portal keeps its own session keys), so the admin page needs no new sign-in.
                    for target in PLAN_PAUSED_ADMIN_PAGES:
                        run(target)
                finally:
                    _pause_ai(False)
                # T1049: bookings past 150% (Starter), the Samma admin Meta count and export button
                # (Starter = "Available on Business"), then broadcasts stopped (Growth) and the
                # export button on a Business tenant.
                _extra_usage(True, "bookings", 400, "uicheck-bookings-150")
                try:
                    for target in PLAN_BOOKINGS_PAGES:
                        run(target)
                    for target in ADMIN_STARTER_PAGES:
                        run(target)
                finally:
                    _extra_usage(False, "bookings", 400, "uicheck-bookings-150")
                _use_plan("growth")
                _extra_usage(True, "broadcast_recipients", 3100, "uicheck-broadcast-stop")
                try:
                    for target in PLAN_BROADCAST_PAGES:
                        run(target)
                finally:
                    _extra_usage(False, "broadcast_recipients", 3100, "uicheck-broadcast-stop")
                _use_plan("business")
                for target in ADMIN_BUSINESS_PAGES:
                    run(target)
                _use_plan(original_plan or "growth")
                if viewport != "desktop":
                    drawer = _check_drawer(page, base_url, viewport)
                    results.append(drawer)
                    print(f"{viewport:7} {'drawer':28} {'; '.join(drawer.problems) or 'ok'}", flush=True)
                context.close()
        finally:
            browser.close()

    _write_report(results, out_dir)
    failed = [r for r in results if r.problems]
    print(f"\n{len(results)} captures, {len(failed)} with problems. Report: {out_dir / 'report.md'}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
