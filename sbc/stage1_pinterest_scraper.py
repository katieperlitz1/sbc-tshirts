"""
Stage 1: Scrape Pinterest search results and download pin images.

Opens Pinterest in a real Chromium browser, searches for the given query,
scrolls to collect the requested number of pin images, and saves them locally.

CLI:
    python -m sbc.stage1_pinterest_scraper --query "funny gen z tshirts" --count 20
    python -m sbc.stage1_pinterest_scraper --query "funny grandpa shirt" --count 50 --verbose

Output folder: downloads/<query-slug>/raw/  (override with --output)

Requires:
    PINTEREST_EMAIL and PINTEREST_PASSWORD in .env
    pip install playwright && playwright install chromium
"""

import json
import logging
import os
import re
import sys
import argparse
import urllib.request
from pathlib import Path
from urllib.parse import quote_plus

from dotenv import load_dotenv
from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeout

load_dotenv()

log = logging.getLogger(__name__)

PINTEREST_HOME = "https://www.pinterest.com"
COOKIE_FILE = Path.home() / ".pinterest_cookies.json"

# Pinterest CDN resolution to request — 736x is the largest reliably available
IMAGE_RESOLUTION = "736x"


def slugify(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def upgrade_image_url(url: str) -> str:
    """Swap any Pinterest CDN resolution prefix to IMAGE_RESOLUTION."""
    return re.sub(r"/\d+x(?:/|$)", f"/{IMAGE_RESOLUTION}/", url)


def _save_cookies(context, cookie_file: Path) -> None:
    cookies = context.cookies()
    cookie_file.write_text(json.dumps(cookies, indent=2))
    log.debug("Saved %d cookies → %s", len(cookies), cookie_file)


def _load_cookies(context, cookie_file: Path) -> bool:
    if not cookie_file.exists():
        return False
    try:
        cookies = json.loads(cookie_file.read_text())
        context.add_cookies(cookies)
        log.debug("Loaded %d cookies from %s", len(cookies), cookie_file)
        return True
    except Exception as exc:
        log.warning("Could not load cookies: %s", exc)
        return False


def _is_logged_in(page) -> bool:
    try:
        page.wait_for_selector(
            '[data-test-id="header-avatar"], [data-test-id="homefeed-feed"], '
            'button[aria-label="Your profile picture"]',
            timeout=6000,
        )
        return True
    except PlaywrightTimeout:
        return False


def _dismiss_modals(page) -> None:
    """Close any sign-up or cookie-consent modals that block the view."""
    for selector in [
        '[data-test-id="signup-modal"] button[aria-label="Close"]',
        'div[role="dialog"] button[aria-label="Close"]',
        'button:has-text("Not now")',
        'button:has-text("No thanks")',
    ]:
        try:
            btn = page.query_selector(selector)
            if btn and btn.is_visible():
                btn.click()
                page.wait_for_timeout(500)
        except Exception:
            pass


def _login(page, email: str, password: str) -> None:
    log.info("Logging into Pinterest …")
    page.goto(f"{PINTEREST_HOME}/login/", wait_until="domcontentloaded")
    page.wait_for_timeout(1500)

    page.fill('[id="email"]', email)
    page.fill('[id="password"]', password)

    # Click whichever submit button is present
    page.click(
        '[data-test-id="registerFormSubmitButton"], '
        'button[type="submit"]:visible',
        timeout=10000,
    )

    # Wait for redirect away from /login/
    page.wait_for_url(re.compile(r"pinterest\.com(?!/login)"), timeout=30000)
    page.wait_for_timeout(2000)
    log.info("Logged in.")


def collect_pin_urls(page, query: str, target: int) -> list[str]:
    """Scroll the search results page and gather up to `target` pin image URLs."""
    search_url = f"{PINTEREST_HOME}/search/pins/?q={quote_plus(query)}"
    log.info("Searching: %s", search_url)
    page.goto(search_url, wait_until="domcontentloaded")
    page.wait_for_timeout(3000)
    _dismiss_modals(page)

    seen: set[str] = set()
    urls: list[str] = []
    no_new_count = 0  # consecutive scrolls with no new images found

    while len(urls) < target and no_new_count < 8:
        # Collect all pinimg.com images currently in the DOM
        imgs = page.query_selector_all('img[src*="pinimg.com"]')
        before = len(urls)

        for img in imgs:
            src = img.get_attribute("src") or ""
            if not src:
                continue

            # Skip avatars and tiny icons — check displayed size
            try:
                box = img.bounding_box()
                if box and (box["width"] < 80 or box["height"] < 80):
                    continue
            except Exception:
                continue

            upgraded = upgrade_image_url(src)
            if upgraded not in seen:
                seen.add(upgraded)
                urls.append(upgraded)
                if len(urls) >= target:
                    break

        gained = len(urls) - before
        log.info(
            "Collected %d/%d  (+%d this scroll)", len(urls), target, gained
        )

        if gained == 0:
            no_new_count += 1
        else:
            no_new_count = 0

        if len(urls) >= target:
            break

        # Scroll down two viewport heights and let Pinterest lazy-load
        page.evaluate("window.scrollBy(0, window.innerHeight * 2)")
        page.wait_for_timeout(2200)

    if len(urls) < target:
        log.warning(
            "Only found %d images (wanted %d). "
            "Pinterest may have fewer results for this query.",
            len(urls),
            target,
        )

    return urls[:target]


def download_images(urls: list[str], output_dir: Path) -> dict[str, int]:
    output_dir.mkdir(parents=True, exist_ok=True)
    results = {"total": len(urls), "success": 0, "failed": 0}

    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/124.0.0.0 Safari/537.36"
        ),
        "Referer": "https://www.pinterest.com/",
    }

    for i, url in enumerate(urls, 1):
        out_path = output_dir / f"pin_{i:04d}.jpg"

        if out_path.exists():
            log.info("Skip %s — already downloaded", out_path.name)
            results["success"] += 1
            continue

        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=15) as resp:
                out_path.write_bytes(resp.read())
            log.info("Saved %s  (%d/%d)", out_path.name, i, len(urls))
            results["success"] += 1
        except Exception as exc:
            log.warning("Failed pin_%04d: %s — %s", i, url, exc)
            results["failed"] += 1

    return results


def run(
    query: str,
    count: int,
    output_dir: Path,
    cookie_file: Path = COOKIE_FILE,
) -> dict[str, int]:
    email = os.environ.get("PINTEREST_EMAIL", "")
    password = os.environ.get("PINTEREST_PASSWORD", "")

    if not email or not password:
        print(
            "ERROR: Set PINTEREST_EMAIL and PINTEREST_PASSWORD in your .env file.",
            file=sys.stderr,
        )
        sys.exit(1)

    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=False,  # Pinterest detects headless and serves CAPTCHAs
            slow_mo=40,
            args=["--disable-blink-features=AutomationControlled"],
        )
        context = browser.new_context(
            viewport={"width": 1280, "height": 900},
            user_agent=(
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            ),
        )
        page = context.new_page()

        # Try stored cookies first; fall back to full login
        _load_cookies(context, cookie_file)
        page.goto(PINTEREST_HOME, wait_until="domcontentloaded")
        page.wait_for_timeout(2000)

        if not _is_logged_in(page):
            _login(page, email, password)

        _save_cookies(context, cookie_file)

        urls = collect_pin_urls(page, query, count)

        _save_cookies(context, cookie_file)  # refresh cookies after session
        browser.close()

    log.info("Downloading %d images → %s", len(urls), output_dir)
    return download_images(urls, output_dir)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Stage 1 — Scrape Pinterest and download pin images"
    )
    parser.add_argument(
        "--query", "-q", required=True, help='Search query e.g. "funny gen z tshirts"'
    )
    parser.add_argument(
        "--count", "-n", type=int, default=20, help="Number of pins to collect (default: 20)"
    )
    parser.add_argument(
        "--output", type=Path, help="Output folder (default: downloads/<query>/raw/)"
    )
    parser.add_argument(
        "--cookie-file", type=Path, default=COOKIE_FILE, help="Cookie jar path"
    )
    parser.add_argument("--verbose", "-v", action="store_true")
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s  %(levelname)-8s  %(message)s",
        datefmt="%H:%M:%S",
    )

    output_dir = args.output or Path("downloads") / slugify(args.query) / "raw"

    print(f"Query : {args.query}")
    print(f"Count : {args.count}")
    print(f"Output: {output_dir}")
    print()

    results = run(args.query, args.count, output_dir, args.cookie_file)

    print(
        f"\nDone. {results['success']}/{results['total']} downloaded"
        + (f", {results['failed']} failed" if results["failed"] else "")
    )
    print(f"Images saved to: {output_dir}")

    if results["failed"]:
        sys.exit(1)


if __name__ == "__main__":
    main()
