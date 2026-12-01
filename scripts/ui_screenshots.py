"""Screenshot check for the platform admin dashboard.

Signs in to a locally running dashboard (``local_dev_server.py`` against a disposable,
seeded database), opens each main page at desktop and phone width, saves a full-page
screenshot of each, and fails when a page is broken:

- the page answers with an HTTP error, or lands somewhere other than expected
  (for example the sign-in page, or a redirect that went to the wrong place);
- the browser reports a JavaScript error, a console error, or a failed same-origin
  request (stylesheet, script, image);
- at phone width the page is wider than the screen (horizontal scrolling).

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
from dataclasses import dataclass, field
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
    Page("business_new_quotation", f"/tenants/{CINDY}/quotations/new"),
    Page("business_whatsapp", f"/tenants/{CINDY}/whatsapp"),
    Page("business_members", f"/tenants/{CINDY}/members"),
    Page("business_subscription", f"/tenants/{CINDY}/subscription"),
    Page("business_audit", f"/tenants/{CINDY}/audit"),
    Page("business_playground", f"/tenants/{CINDY}/playground"),
    Page("second_business_studio", f"/tenants/{TEST_BAKERY}/studio"),
)

VIEWPORTS = {
    "desktop": {"width": 1440, "height": 900},
    "mobile": {"width": 390, "height": 844},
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


def _sign_in(page, base_url: str, email: str, password: str) -> None:
    page.goto(f"{base_url}/login", wait_until="networkidle")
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
        if msg.type == "error":
            events.append(f"console error: {msg.text[:300]}")

    def on_page_error(error):
        events.append(f"JavaScript error: {str(error)[:300]}")

    def on_response(response):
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

        if response is None or response.status >= 400:
            result.problems.append(f"page answered HTTP {response.status if response else 'none'}")
        expected = target.expect_path or target.path.split("?", 1)[0]
        landed = urlsplit(page.url).path
        if landed.rstrip("/") != expected.rstrip("/"):
            result.problems.append(f"ended on {landed}, expected {expected}")

        if viewport == "mobile":
            overflow = page.evaluate(
                "() => document.documentElement.scrollWidth - window.innerWidth"
            )
            if overflow > 1:
                result.problems.append(f"wider than the phone screen by {overflow}px")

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
        f"{len(results)} captures ({len(PAGES)} pages x {len(VIEWPORTS)} widths), "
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
                _sign_in(page, base_url, email, password)
                for target in PAGES:
                    result = _check(page, base_url, target, viewport, out_dir)
                    results.append(result)
                    status = "ok" if not result.problems else "; ".join(result.problems)
                    print(f"{viewport:7} {target.name:28} {status}", flush=True)
                context.close()
        finally:
            browser.close()

    _write_report(results, out_dir)
    failed = [r for r in results if r.problems]
    print(f"\n{len(results)} captures, {len(failed)} with problems. Report: {out_dir / 'report.md'}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
