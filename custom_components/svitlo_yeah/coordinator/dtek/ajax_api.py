"""Base coordinator for DTEK live (cookie-based) API implementations."""

from __future__ import annotations

import datetime
import json
import logging
import os
from pathlib import Path
from typing import TYPE_CHECKING

import aiohttp
from homeassistant.util import dt as dt_utils

from ...api.dtek.ajax_api import CookieRefreshNeeded, DtekAjaxAPIBase
from ...const import CONF_COOKIE_FILE, CONF_REFRESH_URL
from .base import DtekCoordinatorBase

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant

LOGGER = logging.getLogger(__name__)

_REFRESH_TIMEOUT = aiohttp.ClientTimeout(total=120)


def _entry_value(entry: ConfigEntry, key: str, default: str = "") -> str:
    """Return value from options first, then data, then default."""
    return entry.options.get(key, entry.data.get(key, default))


class DtekAjaxCoordinator(DtekCoordinatorBase):
    """Coordinator for DTEK APIs that use file-based cookie authentication.

    Cookies are read from a JSON file written by the DTEK Cookie Fetcher add-on.
    The file is re-read whenever its mtime changes.  On an Incapsula block the
    coordinator POSTs to the add-on's /refresh endpoint (if configured), reloads
    the file, and retries the AJAX request exactly once.
    """

    _api_class: type[DtekAjaxAPIBase]

    def __init__(self, hass: HomeAssistant, config_entry: ConfigEntry) -> None:
        """Initialize."""
        super().__init__(hass=hass, config_entry=config_entry)

        self._cookie_file: str = _entry_value(config_entry, CONF_COOKIE_FILE)
        self._refresh_url: str = _entry_value(config_entry, CONF_REFRESH_URL)

        # In-memory credential cache.
        # Never written back to entry.options — doing so triggers the update-
        # listener, which reloads the entry and resets api._last_update.
        self._cached_cookies: dict[str, str] = {}
        self._cached_user_agent: str | None = None
        self._cookie_file_mtime: float = 0.0

        self.api = self._api_class(
            cookies=self._cached_cookies,
            group=self.group,
            user_agent=None,
        )

    # ── File helpers ──────────────────────────────────────────────────────────

    def _read_cookie_file_sync(self) -> str:
        """Read the cookie file (runs in an executor thread)."""
        return Path(self._cookie_file).read_text(encoding="utf-8")

    async def _load_cookies_from_file(self, *, force: bool = False) -> bool:
        """Reload the cookie JSON file when its mtime has advanced.

        Args:
            force: Skip the mtime check and always reload.

        Returns:
            ``True`` if the in-memory cache was updated.
        """
        if not self._cookie_file:
            LOGGER.warning(
                "cookie_file is not configured — open the integration options to set it"
            )
            return False

        try:
            stat: os.stat_result = await self.hass.async_add_executor_job(
                os.stat, self._cookie_file
            )
        except OSError:
            LOGGER.warning("Cookie file not accessible: %s", self._cookie_file)
            return False

        if not force and stat.st_mtime <= self._cookie_file_mtime:
            return False  # Unchanged

        try:
            text: str = await self.hass.async_add_executor_job(
                self._read_cookie_file_sync
            )
            payload: dict = json.loads(text)
        except (OSError, json.JSONDecodeError):
            LOGGER.exception("Failed to read/parse cookie file: %s", self._cookie_file)
            return False

        self._cached_cookies = payload.get("cookies", {})
        self._cached_user_agent = payload.get("user_agent")
        self._cookie_file_mtime = stat.st_mtime
        LOGGER.debug(
            "Loaded %d cookies from %s (ua=%.30s…)",
            len(self._cached_cookies),
            self._cookie_file,
            self._cached_user_agent or "",
        )
        return True

    async def _call_refresh_url(self) -> None:
        """POST to the add-on /refresh endpoint and wait for completion.

        Errors are logged but not re-raised so the coordinator can still
        attempt to read whatever the file currently contains.
        """
        LOGGER.info("Triggering cookie refresh at %s …", self._refresh_url)
        try:
            async with aiohttp.ClientSession() as session:
                async with session.post(
                    self._refresh_url, timeout=_REFRESH_TIMEOUT
                ) as resp:
                    resp.raise_for_status()
                    LOGGER.info("Add-on refresh completed (HTTP %d)", resp.status)
        except aiohttp.ClientError:
            LOGGER.exception("Failed to reach refresh_url: %s", self._refresh_url)

    # ── DataUpdateCoordinator hook ────────────────────────────────────────────

    async def _async_update_data(self) -> None:
        """Fetch data with automatic cookie refresh on Incapsula block.

        Normal path:
          1. Reload cookie file if mtime changed → update api credentials.
          2. Call the parent's _async_update_data() (translations + fetch_data +
             outage-change check).

        Retry path (triggered by CookieRefreshNeeded from fetch_data):
          3. POST to refresh_url if configured.
          4. Force-reload cookie file.
          5. Retry fetch_data() once.
          6. On second failure: fall back to empty data, stay operational.
        """
        if await self._load_cookies_from_file():
            self.api.update_credentials(self._cached_cookies, self._cached_user_agent)

        try:
            await super()._async_update_data()
            return
        except CookieRefreshNeeded as exc:
            LOGGER.warning("%s — attempting cookie refresh", exc)

        # ── Retry ─────────────────────────────────────────────────────────────
        if self._refresh_url:
            await self._call_refresh_url()
        else:
            LOGGER.warning(
                "Incapsula block detected but no refresh_url is configured."
                " Set it in the integration options to enable auto-refresh."
            )

        await self._load_cookies_from_file(force=True)
        self.api.update_credentials(self._cached_cookies, self._cached_user_agent)

        try:
            await self.api.fetch_data()
        except CookieRefreshNeeded:
            LOGGER.error(
                "Cookies still invalid after refresh — check the add-on logs and"
                " the cookie file at %s",
                self._cookie_file,
            )
            self.api._default_to_empty_data()
            return

        # Replicate the two post-fetch steps from DtekCoordinatorBase
        now = dt_utils.now()
        LOGGER.debug("Data fetched for %s (after cookie refresh)", self)
        current_events = self.api.get_events(now, now + datetime.timedelta(hours=24))
        self.check_outage_data_changed(current_events)
