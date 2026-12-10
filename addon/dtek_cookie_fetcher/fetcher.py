"""DTEK Cookie Fetcher — HA local add-on main process.

Launches a headed Chromium session under Xvfb to bypass Incapsula's JS-challenge,
then writes the resulting browser cookies to a shared JSON file.

The browser is started only during an active refresh and shut down immediately
afterwards, keeping the memory footprint near zero between runs.

HTTP API (port 8099, localhost):
  POST /refresh  — trigger an immediate fetch; blocks until done; returns JSON
  GET  /health   — current state: last fetch time, next scheduled fetch, errors
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from aiohttp import web

# ── Paths & constants ─────────────────────────────────────────────────────────

OPTIONS_FILE = Path("/data/options.json")
PROFILE_DIR = Path("/data/browser-profile")
PORT = 8099
DISPLAY = os.environ.get("DISPLAY", ":99")

# System Chromium paths — tried in order, first found wins.
# Debian/Ubuntu: chromium;  some distros: chromium-browser
_CHROMIUM_CANDIDATES = [
    "/usr/bin/chromium",
    "/usr/bin/chromium-browser",
    "/usr/bin/google-chrome",
]


def _find_chromium() -> str:
    """Return the path to the first available system Chromium binary."""
    for path in _CHROMIUM_CANDIDATES:
        if Path(path).exists():
            return path
    msg = f"No Chromium binary found; tried: {_CHROMIUM_CANDIDATES}"
    raise FileNotFoundError(msg)

_CHROMIUM_ARGS: list[str] = [
    "--no-sandbox",
    "--disable-setuid-sandbox",
    "--disable-dev-shm-usage",
    # No real GPU under Xvfb
    "--disable-gpu",
    "--window-size=1280,900",
    # Single tab → single renderer process
    "--renderer-process-limit=1",
    "--disable-background-networking",
]

# ── Logging ───────────────────────────────────────────────────────────────────

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
LOGGER = logging.getLogger("dtek_cookie_fetcher")

# ── Shared state ──────────────────────────────────────────────────────────────

_fetch_lock: asyncio.Lock
_last_result: dict[str, Any] | None = None
_last_error: str | None = None
_next_fetch_at: datetime | None = None


# ── Options ───────────────────────────────────────────────────────────────────

def _load_options() -> dict[str, Any]:
    """Load /data/options.json written by the HA supervisor."""
    try:
        return json.loads(OPTIONS_FILE.read_text(encoding="utf-8"))
    except FileNotFoundError:
        LOGGER.warning("%s not found — using defaults", OPTIONS_FILE)
        return {}
    except json.JSONDecodeError:
        LOGGER.exception("Failed to parse %s — using defaults", OPTIONS_FILE)
        return {}


# ── Browser helpers ───────────────────────────────────────────────────────────

async def _apply_stealth(page: Any) -> None:
    """Apply playwright-stealth to mask automation markers if installed."""
    try:
        from playwright_stealth import stealth_async  # type: ignore[import-untyped]

        await stealth_async(page)
        LOGGER.info("playwright-stealth applied")
    except ImportError:
        LOGGER.warning("playwright-stealth not installed — running without it")


async def _wait_for_cookie(context: Any, name: str, timeout_sec: int) -> bool:
    """Poll the browser context until *name* appears or timeout."""
    for tick in range(timeout_sec):
        cookies = await context.cookies()
        if any(c["name"] == name for c in cookies):
            LOGGER.info("Cookie '%s' appeared after %ds", name, tick)
            return True
        if tick > 0 and tick % 15 == 0:
            LOGGER.info("Waiting for '%s' … %ds elapsed", name, tick)
        await asyncio.sleep(1)
    return False


# ── Core fetch ────────────────────────────────────────────────────────────────

async def run_fetch() -> dict[str, Any] | None:
    """Launch Chromium, navigate, bypass challenge, write cookies JSON.

    Returns the written payload dict on success, or ``None`` on failure.
    The browser context is always closed before returning.
    """
    global _last_result, _last_error  # noqa: PLW0603

    opts = _load_options()
    url: str = opts.get("url", "https://www.dtek-krem.com.ua/ua/shutdowns")
    csrf_cookie: str = opts.get("csrf_cookie", "_csrf-dtek-krem")
    output_file = Path(opts.get("output_file", "/share/svitlo_yeah/dtek_krem_cookies.json"))
    timeout_sec: int = int(opts.get("timeout_sec", 90))
    stealth: bool = bool(opts.get("stealth", True))

    LOGGER.info(
        "Fetch started — url=%s csrf_cookie=%s timeout=%ds stealth=%s",
        url,
        csrf_cookie,
        timeout_sec,
        stealth,
    )

    # Import here so the module stays importable without playwright installed
    from playwright.async_api import async_playwright  # noqa: PLC0415

    result: dict[str, Any] | None = None
    try:
        async with async_playwright() as pw:
            context = await pw.chromium.launch_persistent_context(
                user_data_dir=str(PROFILE_DIR),
                headless=False,
                executable_path=_find_chromium(),
                args=_CHROMIUM_ARGS,
            )
            try:
                page = context.pages[0] if context.pages else await context.new_page()

                if stealth:
                    await _apply_stealth(page)

                await page.goto(url, wait_until="domcontentloaded", timeout=60_000)

                if csrf_cookie:
                    passed = await _wait_for_cookie(context, csrf_cookie, timeout_sec)
                else:
                    # No specific cookie — wait for network to settle
                    LOGGER.info("No csrf_cookie set; waiting for networkidle …")
                    try:
                        await page.wait_for_load_state(
                            "networkidle", timeout=timeout_sec * 1000
                        )
                        passed = True
                    except Exception:
                        LOGGER.warning("networkidle timeout; proceeding with available cookies")
                        passed = True

                if not passed:
                    msg = f"Timed out waiting for '{csrf_cookie}' after {timeout_sec}s"
                    LOGGER.error(msg)
                    _last_error = msg
                    return None

                all_cookies = await context.cookies()
                cookie_dict: dict[str, str] = {c["name"]: c["value"] for c in all_cookies}
                user_agent: str = await page.evaluate("() => navigator.userAgent")

            finally:
                # Always close the browser — keep memory footprint near zero
                await context.close()

    except Exception:
        LOGGER.exception("Browser session failed")
        _last_error = "Browser session raised an exception — see logs"
        return None

    result = {
        "cookies": cookie_dict,
        "user_agent": user_agent,
        "fetched_at": datetime.now(UTC).isoformat(),
    }

    output_file.parent.mkdir(parents=True, exist_ok=True)
    output_file.write_text(
        json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    LOGGER.info(
        "Wrote %d cookies to %s", len(cookie_dict), output_file
    )

    _last_result = result
    _last_error = None
    return result


# ── HTTP handlers ─────────────────────────────────────────────────────────────

async def handle_refresh(request: web.Request) -> web.Response:  # noqa: ARG001
    """POST /refresh — trigger an immediate fetch and wait for it to complete."""
    if _fetch_lock.locked():
        return web.json_response(
            {"ok": False, "error": "fetch already in progress"},
            status=409,
        )

    async with _fetch_lock:
        result = await run_fetch()

    if result is None:
        return web.json_response(
            {"ok": False, "error": _last_error or "unknown error"},
            status=500,
        )
    return web.json_response({"ok": True, **result})


async def handle_health(request: web.Request) -> web.Response:  # noqa: ARG001
    """GET /health — return current status as JSON."""
    opts = _load_options()
    return web.json_response(
        {
            "ok": True,
            "busy": _fetch_lock.locked(),
            "last_fetch_at": _last_result.get("fetched_at") if _last_result else None,
            "last_error": _last_error,
            "next_fetch_at": _next_fetch_at.isoformat() if _next_fetch_at else None,
            "output_file": opts.get(
                "output_file", "/share/svitlo_yeah/dtek_krem_cookies.json"
            ),
            "url": opts.get("url", ""),
            "csrf_cookie": opts.get("csrf_cookie", ""),
        }
    )


# ── Scheduler ─────────────────────────────────────────────────────────────────

async def _scheduler_loop() -> None:
    """Background task: initial fetch on startup, then every interval_hours."""
    global _next_fetch_at  # noqa: PLW0603

    # Initial fetch on add-on start
    LOGGER.info("Performing initial fetch on startup …")
    async with _fetch_lock:
        await run_fetch()

    while True:
        opts = _load_options()
        interval_hours: int = int(opts.get("interval_hours", 12))

        if interval_hours <= 0:
            LOGGER.info("interval_hours=0 — scheduled refresh disabled; sleeping 1h")
            _next_fetch_at = None
            await asyncio.sleep(3600)
            continue

        _next_fetch_at = datetime.now(UTC) + timedelta(hours=interval_hours)
        LOGGER.info(
            "Next scheduled fetch at %s (in %dh)",
            _next_fetch_at.isoformat(),
            interval_hours,
        )

        await asyncio.sleep(interval_hours * 3600)

        LOGGER.info("Scheduled fetch triggered")
        async with _fetch_lock:
            await run_fetch()


# ── Entry-point ───────────────────────────────────────────────────────────────

async def _main() -> None:
    global _fetch_lock  # noqa: PLW0603

    # Lock must be created inside the running event loop
    _fetch_lock = asyncio.Lock()

    app = web.Application()
    app.router.add_post("/refresh", handle_refresh)
    app.router.add_get("/health", handle_health)

    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()
    LOGGER.info("HTTP API listening on 0.0.0.0:%d", PORT)

    await _scheduler_loop()


if __name__ == "__main__":
    asyncio.run(_main())
