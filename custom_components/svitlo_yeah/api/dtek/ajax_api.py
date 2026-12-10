"""Base for DTEK live (cookie-based) API implementations."""

from __future__ import annotations

import base64
import logging
import re
import secrets
import string
from urllib.parse import unquote

import aiohttp

from .base import DtekAPIBase

LOGGER = logging.getLogger(__name__)

_INITIAL_UPDATE = "01.01.2020 00:00"
_CSRF_TOKEN_RE = re.compile(r's:\d+:"([^"]+)";\}$')
_COOKIE_ATTR_NAMES = frozenset(
    {"domain", "path", "expires", "max-age", "samesite", "httponly", "secure", "version", "comment"}
)

_BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:120.0)"
        " Gecko/20100101 Firefox/120.0"
    ),
    "Accept-Language": "uk,en-US;q=0.7,en;q=0.3",
}


class CookieRefreshNeeded(Exception):
    """Raised when the site returns an Incapsula challenge instead of data.

    The coordinator catches this and either triggers an add-on refresh (file
    source) or logs an error asking the user to update cookies manually.
    """


def parse_cookie_string(cookie_str: str) -> dict[str, str]:
    """Parse a Cookie header string into a dict, filtering Set-Cookie attributes."""
    cookies = {}
    for part in cookie_str.split(";"):
        part = part.strip()
        if not part:
            continue
        if "=" in part:
            key, _, value = part.partition("=")
            key = key.strip()
            if key.lower() not in _COOKIE_ATTR_NAMES:
                cookies[key] = value.strip()
    return cookies


def _extract_raw_csrf_token(csrf_cookie_value: str, log_prefix: str) -> str | None:
    """Extract raw CSRF token from Yii2 _csrf cookie value.

    Cookie format (URL-encoded PHP serialized):
    hash:2:{i:0;s:N:"_csrf-dtek-xxx";i:1;s:32:"RAW_TOKEN";}
    """
    decoded = unquote(csrf_cookie_value)
    match = _CSRF_TOKEN_RE.search(decoded)
    if match:
        return match.group(1)
    LOGGER.warning("%s: Cannot extract raw token from CSRF cookie: %s", log_prefix, decoded)
    return None


def _mask_csrf_token(raw_token: str) -> str:
    """Generate a Yii2-compatible masked CSRF token.

    Yii2 masking: base64url(mask + (mask XOR raw_token))
    where mask is a random string of the same length as raw_token.
    """
    alphabet = string.ascii_letters + string.digits + "-_"
    mask = "".join(secrets.choice(alphabet) for _ in range(len(raw_token)))
    xored = bytes(a ^ b for a, b in zip(mask.encode(), raw_token.encode()))
    masked = base64.b64encode(mask.encode() + xored).decode()
    return masked.translate(str.maketrans("+/", "-_"))


class DtekAjaxAPIBase(DtekAPIBase):
    """Base for DTEK APIs that use cookie-based Yii2 CSRF authentication."""

    _csrf_cookie_name: str = ""
    _ajax_url: str = ""
    _shutdowns_url: str = ""
    _origin: str = ""
    _log_prefix: str = "DTEK"

    def __init__(
        self,
        cookies: dict[str, str],
        group: str | None = None,
        user_agent: str | None = None,
    ) -> None:
        """Initialize with browser cookies and optional User-Agent override.

        Args:
            cookies:    Browser cookies dict (must include the CSRF cookie).
            group:      Outage group identifier (e.g. "1.1").
            user_agent: Override the default User-Agent header.  Incapsula ties
                        a session to the UA that passed the JS-challenge, so the
                        value from the add-on JSON file should be passed here.
        """
        super().__init__(group)
        self._cookies = cookies
        self._user_agent = user_agent
        self._last_update: str = _INITIAL_UPDATE

    def update_credentials(
        self,
        cookies: dict[str, str],
        user_agent: str | None = None,
    ) -> None:
        """Replace stored cookies and optional User-Agent without resetting fetch state.

        Called by the coordinator after loading a fresh cookie file so that the
        ``_last_update`` timestamp (used for the checkDisconUpdate delta) is
        preserved across credential rotations.
        """
        self._cookies = cookies
        if user_agent is not None:
            self._user_agent = user_agent

    def _get_request_headers(self) -> dict[str, str]:
        """Build request headers, substituting user_agent when provided."""
        headers = dict(_BROWSER_HEADERS)
        if self._user_agent:
            headers["User-Agent"] = self._user_agent
        return headers

    def _get_csrf_token(self) -> str | None:
        """Build a masked CSRF token from the stored _csrf cookie."""
        csrf_cookie = self._cookies.get(self._csrf_cookie_name)
        if not csrf_cookie:
            LOGGER.error("%s: %s cookie not found", self._log_prefix, self._csrf_cookie_name)
            return None
        raw_token = _extract_raw_csrf_token(csrf_cookie, self._log_prefix)
        if not raw_token:
            return None
        return _mask_csrf_token(raw_token)

    def _default_to_empty_data(self) -> None:
        """Fall back to an empty (but valid) `fact` if nothing has been fetched yet.

        The live API returns a `fact` like ``{"data": {...}, "update": ...}`` and,
        when there are no outages at all, ``fact["data"]`` is an empty list ``[]``.
        We mirror that shape with an empty dataset so downstream code treats it as
        "no power outages" instead of leaving self.data as None ("no data at all").
        Existing cached data is never overwritten.
        """
        if self.data is None:
            self.data = {"data": {}}

    async def fetch_data(self) -> None:
        """Fetch outage data from the DTEK live API.

        Raises:
            CookieRefreshNeeded: When the CSRF cookie is absent or when the
                site returns an Incapsula challenge (HTTP 403 or HTML body).
                The coordinator is expected to refresh cookies and retry once.
        """
        csrf_token = self._get_csrf_token()
        if not csrf_token:
            raise CookieRefreshNeeded(
                f"{self._log_prefix}: {self._csrf_cookie_name} cookie missing or unparseable"
            )

        # Python's http.cookies rejects cookie names that match HTTP attribute names
        # (domain, path, expires, …).  Filter them out before handing to aiohttp.
        safe_cookies = {
            k: v for k, v in self._cookies.items()
            if k.lower() not in _COOKIE_ATTR_NAMES
        }

        try:
            async with aiohttp.ClientSession(cookies=safe_cookies) as session:
                async with session.post(
                    self._ajax_url,
                    headers={
                        **self._get_request_headers(),
                        "Accept": "application/json, text/javascript, */*; q=0.01",
                        "Referer": self._shutdowns_url,
                        "X-CSRF-Token": csrf_token,
                        "X-Requested-With": "XMLHttpRequest",
                        "Origin": self._origin,
                        "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
                    },
                    data={
                        "method": "checkDisconUpdate",
                        "update": self._last_update,
                    },
                    timeout=aiohttp.ClientTimeout(total=30),
                ) as response:
                    if response.status == 403:  # noqa: PLR2004
                        raise CookieRefreshNeeded(
                            f"{self._log_prefix}: HTTP 403 — cookies blocked by Incapsula"
                        )
                    content_type = response.headers.get("Content-Type", "")
                    if "text/html" in content_type:
                        raise CookieRefreshNeeded(
                            f"{self._log_prefix}: HTML response from AJAX endpoint"
                            " — Incapsula challenge stub"
                        )
                    response.raise_for_status()
                    data = await response.json(content_type=None)

        except CookieRefreshNeeded:
            raise
        except (aiohttp.ClientError, ValueError):
            LOGGER.exception("%s: Error fetching outage data", self._log_prefix)
            self._default_to_empty_data()
            return

        if not data:
            LOGGER.warning("%s: Empty response", self._log_prefix)
            self._default_to_empty_data()
            return

        if not data.get("result"):
            LOGGER.debug(
                "%s: No update since %s — cached data still valid",
                self._log_prefix,
                self._last_update,
            )
            self._default_to_empty_data()
            return

        fact = data.get("fact")
        if not fact:
            LOGGER.warning("%s: result=True but no 'fact' in response", self._log_prefix)
            self._default_to_empty_data()
            return

        self.data = fact
        if "update" in fact:
            self._last_update = fact["update"]
        LOGGER.debug("%s: Data updated, update=%s", self._log_prefix, self._last_update)
