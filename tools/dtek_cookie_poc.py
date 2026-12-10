#!/usr/bin/env python3
"""Proof-of-concept: bypass Incapsula JS-challenge via Playwright and dump cookies.

Launches Chromium in **headed** mode under Xvfb (not headless), navigates to
the target URL, and waits either for a specific cookie to appear (--csrf-cookie)
or for the page to become fully interactive (--wait-selector).  Outputs the
resulting cookies + User-Agent as JSON.

Works with any Yii2/Incapsula-protected DTEK site (KREM, OEM, …) and
in principle with any site that requires a JS challenge before setting a cookie.

Usage:
    # DTEK KREM
    DISPLAY=:99 python tools/dtek_cookie_poc.py \\
        --url https://www.dtek-krem.com.ua/ua/shutdowns \\
        --csrf-cookie _csrf-dtek-krem

    # DTEK OEM
    DISPLAY=:99 python tools/dtek_cookie_poc.py \\
        --url https://www.dtek-oem.com.ua/ua/shutdowns \\
        --csrf-cookie _csrf-dtek-oem

    # Any other site — just wait for the page to load and dump all cookies
    DISPLAY=:99 python tools/dtek_cookie_poc.py \\
        --url https://example.com/protected-page

    # Via Docker (see tools/Dockerfile.dtek_cookie_poc)
    docker run --rm -v $PWD/out:/out dtek-cookie-poc \\
        --url https://www.dtek-oem.com.ua/ua/shutdowns \\
        --csrf-cookie _csrf-dtek-oem

Dependencies:
    pip install playwright
    playwright install chromium
    # optional stealth mode:
    pip install playwright-stealth
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from playwright.async_api import BrowserContext, Page

LOGGER = logging.getLogger(__name__)

_DEFAULT_TIMEOUT: int = 90
_DEFAULT_PROFILE: str = str(Path.home() / ".incapsula-profile")
_POLL_INTERVAL: float = 1.0

_CHROMIUM_ARGS: list[str] = [
    "--no-sandbox",
    "--disable-setuid-sandbox",
    "--disable-dev-shm-usage",
    # Keep GPU disabled when running under Xvfb (no real GPU available)
    "--disable-gpu",
    "--window-size=1280,900",
    # Reduce memory footprint for single-tab use
    "--renderer-process-limit=1",
    "--disable-background-networking",
]


async def _apply_stealth(page: Page) -> None:
    """Apply playwright-stealth if the package is installed."""
    try:
        from playwright_stealth import stealth_async  # type: ignore[import-untyped]

        await stealth_async(page)
        LOGGER.info("Stealth mode active (playwright-stealth applied)")
    except ImportError:
        LOGGER.warning(
            "playwright-stealth is not installed; running without it. "
            "Install with: pip install playwright-stealth"
        )


async def _wait_for_cookie(
    context: BrowserContext,
    cookie_name: str,
    timeout_sec: int,
) -> bool:
    """Poll the browser context until *cookie_name* appears."""
    for tick in range(timeout_sec):
        cookies = await context.cookies()
        if any(c["name"] == cookie_name for c in cookies):
            LOGGER.info("Cookie '%s' found after ~%ds", cookie_name, tick)
            return True
        if tick % 10 == 0 and tick > 0:
            LOGGER.info("Still waiting for '%s'… (%ds elapsed)", cookie_name, tick)
        await asyncio.sleep(_POLL_INTERVAL)
    return False


async def _wait_for_selector(page: Page, selector: str, timeout_ms: int) -> bool:
    """Wait until *selector* appears in the DOM."""
    try:
        await page.wait_for_selector(selector, timeout=timeout_ms)
        return True
    except Exception:
        LOGGER.warning("Selector '%s' did not appear within timeout", selector)
        return False


async def fetch_cookies(
    url: str,
    profile_dir: str,
    timeout_sec: int,
    *,
    csrf_cookie: str | None = None,
    wait_selector: str | None = None,
    stealth: bool = False,
) -> dict[str, object]:
    """Navigate to *url* and return cookies + UA after the challenge resolves.

    Args:
        url:          Target page URL.
        profile_dir:  Path to a persistent Chromium profile (created if absent).
        timeout_sec:  Seconds to wait for the challenge to resolve.
        csrf_cookie:  If given, wait until this cookie name appears.
        wait_selector:CSS selector to wait for instead of a specific cookie.
        stealth:      Apply playwright-stealth before navigation.

    Returns:
        ``{"cookies": {...}, "user_agent": "...", "fetched_at": "..."}``
        or ``{}`` on timeout/error.
    """
    # Import inside function so the module is importable without playwright installed.
    from playwright.async_api import async_playwright  # noqa: PLC0415

    display = os.environ.get("DISPLAY", ":99")
    LOGGER.info("DISPLAY=%s  profile=%s", display, profile_dir)

    async with async_playwright() as pw:
        context = await pw.chromium.launch_persistent_context(
            user_data_dir=profile_dir,
            headless=False,
            args=_CHROMIUM_ARGS,
        )

        page = context.pages[0] if context.pages else await context.new_page()

        if stealth:
            await _apply_stealth(page)

        LOGGER.info("Navigating to %s …", url)
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=60_000)
        except Exception:
            LOGGER.exception("Navigation failed")
            await context.close()
            return {}

        passed = False
        if csrf_cookie:
            LOGGER.info(
                "Waiting up to %ds for cookie '%s' …", timeout_sec, csrf_cookie
            )
            passed = await _wait_for_cookie(context, csrf_cookie, timeout_sec)
        elif wait_selector:
            LOGGER.info(
                "Waiting up to %ds for selector '%s' …", timeout_sec, wait_selector
            )
            passed = await _wait_for_selector(page, wait_selector, timeout_sec * 1000)
        else:
            # No specific signal — just wait for network to become idle
            LOGGER.info(
                "No --csrf-cookie or --wait-selector given; "
                "waiting %ds for network idle …",
                timeout_sec,
            )
            try:
                await page.wait_for_load_state(
                    "networkidle", timeout=timeout_sec * 1000
                )
                passed = True
            except Exception:
                LOGGER.warning("Network idle timeout; returning whatever cookies exist")
                passed = True  # still return partial results

        if not passed:
            LOGGER.error("Timed out waiting for challenge to resolve")
            await context.close()
            return {}

        all_cookies = await context.cookies()
        cookie_dict: dict[str, str] = {c["name"]: c["value"] for c in all_cookies}
        user_agent: str = await page.evaluate("() => navigator.userAgent")

        await context.close()

    return {
        "cookies": cookie_dict,
        "user_agent": user_agent,
        "fetched_at": datetime.now(UTC).isoformat(),
    }


def _print_alternatives(url: str, csrf_cookie: str | None) -> None:
    """Print actionable fallback suggestions."""
    target = csrf_cookie or "the expected page element"
    suggestions = f"""\
Incapsula bypass failed — could not detect '{target}' at {url}.

Possible alternatives:

  1. Stealth plugin (recommended first step)
     Install playwright-stealth and run with --stealth.
     It patches navigator.webdriver, Chrome runtime, and other automation markers.
     Tradeoff: adds ~200ms overhead; may not work if Incapsula updates its detection.

  2. Longer timeout
     Use --timeout 180.  First-visit challenges can take 60-90 s on cold IPs.

  3. Reuse a saved profile
     Once the profile directory has passed the challenge, its visid_incap_* cookie is
     trusted for subsequent visits.  Pass the same --profile-dir every run.

  4. Firefox instead of Chromium
     Edit fetch_cookies() to use pw.firefox.launch_persistent_context().
     Firefox has a different fingerprint that sometimes bypasses bot-detection.
     Tradeoff: larger image; playwright-stealth supports Chromium best.

  5. Residential proxy
     Datacenter IPs (cloud VMs, Docker on CI) are often pre-blocked.
     Add proxy_server="socks5://user:pass@host:port" to launch_persistent_context().
     Tradeoff: costs money, adds latency.

  6. Manual cookie export (no Playwright needed)
     Open the page once in a real browser, export cookies via EditThisCookie or
     DevTools (Application → Cookies), and paste them into the HA integration
     options manually — the integration accepts the raw Cookie header string.
"""
    print(suggestions, file=sys.stderr)


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Bypass Incapsula JS-challenge via headed Chromium + Xvfb "
            "and dump browser cookies as JSON."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument(
        "--url",
        required=True,
        metavar="URL",
        help=(
            "Target page URL, e.g. "
            "https://www.dtek-krem.com.ua/ua/shutdowns"
        ),
    )
    parser.add_argument(
        "--csrf-cookie",
        metavar="NAME",
        default=None,
        help=(
            "Wait until this cookie name appears (e.g. _csrf-dtek-krem). "
            "If omitted the script waits for network idle instead."
        ),
    )
    parser.add_argument(
        "--wait-selector",
        metavar="CSS",
        default=None,
        help="CSS selector to wait for instead of a cookie (alternative to --csrf-cookie).",
    )
    parser.add_argument(
        "--profile-dir",
        default=_DEFAULT_PROFILE,
        metavar="DIR",
        help=f"Persistent browser profile directory (default: {_DEFAULT_PROFILE})",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=_DEFAULT_TIMEOUT,
        metavar="N",
        help=f"Seconds to wait for challenge (default: {_DEFAULT_TIMEOUT})",
    )
    parser.add_argument(
        "--stealth",
        action="store_true",
        help="Enable playwright-stealth (pip install playwright-stealth)",
    )
    parser.add_argument(
        "--out",
        metavar="FILE",
        help="Write JSON output to FILE instead of stdout",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Enable DEBUG logging",
    )
    return parser.parse_args()


def main() -> None:
    """CLI entry-point."""
    args = _parse_args()
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s: %(message)s",
    )

    result = asyncio.run(
        fetch_cookies(
            url=args.url,
            profile_dir=args.profile_dir,
            timeout_sec=args.timeout,
            csrf_cookie=args.csrf_cookie,
            wait_selector=args.wait_selector,
            stealth=args.stealth,
        )
    )

    if not result:
        _print_alternatives(args.url, args.csrf_cookie)
        sys.exit(1)

    if args.csrf_cookie:
        csrf = str(result.get("cookies", {}).get(args.csrf_cookie, ""))  # type: ignore[union-attr]
        LOGGER.info(
            "SUCCESS — %s: %s…", args.csrf_cookie, csrf[:40] if csrf else "(not found)"
        )

    payload = json.dumps(result, indent=2, ensure_ascii=False)
    if args.out:
        Path(args.out).write_text(payload, encoding="utf-8")
        LOGGER.info("Written to %s", args.out)
    else:
        print(payload)


if __name__ == "__main__":
    main()
