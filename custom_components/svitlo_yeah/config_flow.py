"""Config flow for Svitlo Yeah integration."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any

import voluptuous as vol
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.core import callback
from homeassistant.helpers.selector import (
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
)

from .api.dtek.ajax_api import CookieRefreshNeeded
from .api.dtek.json import DtekAPIJson
from .api.dtek.krem import DtekKremAPI
from .api.dtek.oem import DtekOemAPI
from .api.e_svitlo import ESvitloClient
from .api.yasno import YASNO_REGIONS_ENDPOINT, YasnoApi
from .const import (
    CONF_ACCOUNT_ID,
    CONF_ADDRESS_STR,
    CONF_COOKIE_FILE,
    CONF_GROUP,
    CONF_PROVIDER,
    CONF_PROVIDER_TYPE,
    CONF_REFRESH_URL,
    CONF_REGION,
    DOMAIN,
    DTEK_OEM_SHUTDOWNS_URL,
    DTEK_PROVIDER_URLS,
    NAME,
    PROVIDER_TYPE_DTEK_JSON,
    PROVIDER_TYPE_DTEK_KREM,
    PROVIDER_TYPE_DTEK_OEM,
    PROVIDER_TYPE_E_SVITLO,
    PROVIDER_TYPE_YASNO,
)
from .models.providers import (
    BaseProvider,
    DTEKJsonProvider,
    DtekKremProvider,
    DtekOemProvider,
    ESvitloProvider,
    YasnoProvider,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

    from .models import YasnoRegion


LOGGER = logging.getLogger(__name__)

_DTEK_KREM_DEFAULT_FILE = "/share/svitlo_yeah/dtek_krem_cookies.json"
_DTEK_OEM_DEFAULT_FILE = "/share/svitlo_yeah/dtek_oem_cookies.json"
_DEFAULT_REFRESH_URL = "http://homeassistant.local:8099/refresh"


def get_config_value(
    entry: ConfigEntry | None,
    key: str,
    default: Any = None,
) -> Any:
    """Get a value from the config entry or default."""
    if entry is not None:
        return entry.options.get(key, entry.data.get(key, default))
    return default


def _read_cookie_file(path: str) -> dict[str, Any]:
    """Read and parse a cookie JSON file.

    Returns:
        Parsed payload dict.

    Raises:
        FileNotFoundError: When the file does not exist.
        ValueError: When the file is not valid JSON or missing the ``cookies`` key.
    """
    try:
        payload: dict[str, Any] = json.loads(
            Path(path).read_text(encoding="utf-8")
        )
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid JSON in {path}") from exc
    if "cookies" not in payload:
        raise ValueError(f"Missing 'cookies' key in {path}")
    return payload


class IntegrationOptionsFlow(OptionsFlow):
    """Update cookie file path and add-on refresh URL for DTEK providers."""

    async def async_step_init(
        self, user_input: dict | None = None
    ) -> ConfigFlowResult:
        """Show file-path + refresh-URL form and save on submit."""
        entry = self.config_entry
        provider_type = get_config_value(entry, CONF_PROVIDER_TYPE)
        if provider_type not in (PROVIDER_TYPE_DTEK_KREM, PROVIDER_TYPE_DTEK_OEM):
            # noinspection PyTypeChecker
            return self.async_abort(reason="no_options")

        errors: dict[str, str] = {}
        if user_input is not None:
            cookie_file = user_input[CONF_COOKIE_FILE].strip()
            refresh_url = user_input.get(CONF_REFRESH_URL, "").strip()
            try:
                _read_cookie_file(cookie_file)
            except FileNotFoundError:
                errors["base"] = "cookie_file_not_found"
            except ValueError:
                errors["base"] = "cookie_file_invalid"
            else:
                # noinspection PyTypeChecker
                return self.async_create_entry(
                    data={
                        **entry.options,
                        CONF_COOKIE_FILE: cookie_file,
                        CONF_REFRESH_URL: refresh_url,
                    }
                )

        default_file = (
            _DTEK_KREM_DEFAULT_FILE
            if provider_type == PROVIDER_TYPE_DTEK_KREM
            else _DTEK_OEM_DEFAULT_FILE
        )
        data_schema = vol.Schema(
            {
                vol.Required(
                    CONF_COOKIE_FILE,
                    default=get_config_value(entry, CONF_COOKIE_FILE, default_file),
                ): str,
                vol.Optional(
                    CONF_REFRESH_URL,
                    default=get_config_value(entry, CONF_REFRESH_URL, ""),
                ): str,
            }
        )
        # noinspection PyTypeChecker
        return self.async_show_form(
            step_id="init",
            data_schema=data_schema,
            errors=errors,
        )


class IntegrationConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Svitlo Yeah."""

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> IntegrationOptionsFlow:
        """Return the options flow."""
        return IntegrationOptionsFlow()

    def __init__(self) -> None:
        """Initialize config flow."""
        self.api_yasno = YasnoApi()
        self.available_providers: dict[str, BaseProvider] = {}
        self.data: dict[str, Any] = {}

    async def async_step_user(self, user_input: dict | None = None) -> ConfigFlowResult:
        """Handle the initial step: select provider."""
        if user_input is not None:
            LOGGER.debug("async_step_user: User input: %s", user_input)
            provider_key = user_input[CONF_PROVIDER]
            selected_provider = self.available_providers.get(provider_key)
            if not selected_provider:
                msg = "Invalid provider selection"
                raise ValueError(msg)

            self.data[CONF_PROVIDER_TYPE] = selected_provider.provider_type
            self.data[CONF_PROVIDER] = selected_provider.provider_id
            if selected_provider.provider_type == PROVIDER_TYPE_YASNO:
                self.data[CONF_REGION] = selected_provider.region_id
            elif selected_provider.provider_type == PROVIDER_TYPE_E_SVITLO:
                # noinspection PyTypeChecker
                return await self.async_step_esvitlo_auth()
            elif selected_provider.provider_type == PROVIDER_TYPE_DTEK_KREM:
                # noinspection PyTypeChecker
                return await self.async_step_dtek_krem_config()
            elif selected_provider.provider_type == PROVIDER_TYPE_DTEK_OEM:
                # noinspection PyTypeChecker
                return await self.async_step_dtek_oem_config()

            # noinspection PyTypeChecker
            return await self.async_step_group()

        LOGGER.debug("async_step_user: No User input yet")
        await self.api_yasno.fetch_yasno_regions()
        yasno_regions: list[YasnoRegion] = self.api_yasno.regions  # ty:ignore[invalid-assignment]
        LOGGER.debug("async_step_user: yasno_regions: %s", yasno_regions)
        yasno_providers: list[YasnoProvider] = []
        if yasno_regions:
            for region in yasno_regions:
                yasno_providers.extend(region.dsos)
        else:
            LOGGER.debug(
                "Failed to fetch Yasno regions. Check internet or report issue"
            )

        dtek_providers = [DTEKJsonProvider(region_name=_) for _ in DTEK_PROVIDER_URLS]

        dtek_krem_provider = DtekKremProvider()
        dtek_oem_provider = DtekOemProvider()
        e_svitlo_provider = ESvitloProvider(user_name="sumy", password="")

        all_providers = yasno_providers + dtek_providers + [dtek_krem_provider, dtek_oem_provider, e_svitlo_provider]
        self.available_providers = {_.unique_key: _ for _ in all_providers}

        provider_options = [
            SelectOptionDict(
                label=_.translation_key,
                value=_.unique_key,
            )
            for _ in self.available_providers.values()
        ]

        data_schema = vol.Schema(
            {
                vol.Required(
                    CONF_PROVIDER,
                    default=get_config_value(None, CONF_PROVIDER),
                ): SelectSelector(
                    SelectSelectorConfig(
                        options=provider_options,
                        translation_key="provider",
                        mode=SelectSelectorMode.DROPDOWN,
                        sort=False,
                    ),
                ),
            },
        )

        # noinspection PyTypeChecker
        return self.async_show_form(step_id="user", data_schema=data_schema)

    async def async_step_group(
        self, user_input: dict | None = None
    ) -> ConfigFlowResult:
        """Handle the initial step: select group."""
        if user_input is not None:
            LOGGER.debug("async_step_group: User input: %s", user_input)
            self.data.update(user_input)

            LOGGER.info("async_step_group: Done. Creating entry from %s", self.data)
            # noinspection PyTypeChecker
            return self.async_create_entry(title=NAME, data=self.data)

        LOGGER.debug("async_step_user: No User input yet")

        region_id = self.data.get(CONF_REGION)
        provider_id = self.data[CONF_PROVIDER]
        provider_type = self.data[CONF_PROVIDER_TYPE]

        groups = []
        errors: dict[str, str] | None = None
        description_placeholders: Mapping[str, str] | None = None
        if provider_type == PROVIDER_TYPE_YASNO:
            if region_id and provider_id:
                temp_api = YasnoApi(
                    region_id=region_id,
                    provider_id=provider_id,
                )
                await temp_api.fetch_planned_outage_data()
                groups = temp_api.get_yasno_groups()
                if not groups:
                    description_placeholders = {"url": YASNO_REGIONS_ENDPOINT}
                    # noinspection PyTypeChecker
                    return self.async_abort(
                        reason="yasno_connection_error",
                        description_placeholders=description_placeholders,
                    )

        elif provider_type == PROVIDER_TYPE_DTEK_JSON and provider_id:
            urls = DTEK_PROVIDER_URLS.get(provider_id, [])
            if urls:
                temp_api = DtekAPIJson(urls=urls, group=None)
                await temp_api.fetch_data()
                groups = temp_api.get_dtek_region_groups()
                if not groups:
                    description_placeholders = {
                        "urls": urls[0] if len(urls) == 1 else urls
                    }  # ty:ignore[invalid-assignment]
                    # noinspection PyTypeChecker
                    return self.async_abort(
                        reason="dtek_json_empty_data",
                        description_placeholders=description_placeholders,
                    )

        elif provider_type == PROVIDER_TYPE_DTEK_KREM:
            cookie_file = self.data.get(CONF_COOKIE_FILE, "")
            try:
                payload = _read_cookie_file(cookie_file)
            except (FileNotFoundError, ValueError):
                # noinspection PyTypeChecker
                return self.async_abort(reason="dtek_krem_empty_data")
            temp_api = DtekKremAPI(
                cookies=payload["cookies"],
                group=None,
                user_agent=payload.get("user_agent"),
            )
            try:
                await temp_api.fetch_data()
            except CookieRefreshNeeded:
                LOGGER.warning("DTEK KREM: Incapsula block during setup — cookies may be stale")
            groups = temp_api.get_dtek_region_groups()
            if not groups:
                # noinspection PyTypeChecker
                return self.async_abort(reason="dtek_krem_empty_data")

        elif provider_type == PROVIDER_TYPE_DTEK_OEM:
            cookie_file = self.data.get(CONF_COOKIE_FILE, "")
            try:
                payload = _read_cookie_file(cookie_file)
            except (FileNotFoundError, ValueError):
                # noinspection PyTypeChecker
                return self.async_abort(reason="dtek_oem_empty_data")
            temp_api = DtekOemAPI(
                cookies=payload["cookies"],
                group=None,
                user_agent=payload.get("user_agent"),
            )
            try:
                await temp_api.fetch_data()
            except CookieRefreshNeeded:
                LOGGER.warning("DTEK OEM: Incapsula block during setup — cookies may be stale")
            groups = temp_api.get_dtek_region_groups()
            if not groups:
                # noinspection PyTypeChecker
                return self.async_abort(reason="dtek_oem_empty_data")

        data_schema = vol.Schema(
            {
                vol.Required(
                    CONF_GROUP,
                    default=get_config_value(None, CONF_GROUP),
                ): SelectSelector(
                    SelectSelectorConfig(
                        options=groups,
                        translation_key="group",
                    ),
                ),
            },
        )

        if not description_placeholders:
            description_placeholders = {
                "yasno_url": "https://static.yasno.ua/kyiv/outages",
                "dtek_url": "https://www.dtek-krem.com.ua/ua/shutdowns",
            }

        # noinspection PyTypeChecker
        return self.async_show_form(
            step_id="group",
            data_schema=data_schema,
            errors=errors,
            description_placeholders=description_placeholders,
        )

    async def async_step_dtek_krem_config(
        self, user_input: dict | None = None
    ) -> ConfigFlowResult:
        """Configure the cookie file path for DTEK KREM."""
        return await self._async_step_dtek_ajax_config(
            user_input=user_input,
            step_id="dtek_krem_config",
            default_file=_DTEK_KREM_DEFAULT_FILE,
            empty_data_reason="dtek_krem_empty_data",
        )

    async def async_step_dtek_oem_config(
        self, user_input: dict | None = None
    ) -> ConfigFlowResult:
        """Configure the cookie file path for DTEK OEM."""
        return await self._async_step_dtek_ajax_config(
            user_input=user_input,
            step_id="dtek_oem_config",
            default_file=_DTEK_OEM_DEFAULT_FILE,
            empty_data_reason="dtek_oem_empty_data",
        )

    async def _async_step_dtek_ajax_config(
        self,
        *,
        user_input: dict | None,
        step_id: str,
        default_file: str,
        empty_data_reason: str,
    ) -> ConfigFlowResult:
        """Shared handler: validate cookie file, store path, proceed to group."""
        errors: dict[str, str] = {}

        if user_input is not None:
            cookie_file = user_input[CONF_COOKIE_FILE].strip()
            refresh_url = user_input.get(CONF_REFRESH_URL, "").strip()
            try:
                _read_cookie_file(cookie_file)
            except FileNotFoundError:
                errors["base"] = "cookie_file_not_found"
            except ValueError:
                errors["base"] = "cookie_file_invalid"
            else:
                self.data[CONF_COOKIE_FILE] = cookie_file
                self.data[CONF_REFRESH_URL] = refresh_url
                # noinspection PyTypeChecker
                return await self.async_step_group()

        data_schema = vol.Schema(
            {
                vol.Required(CONF_COOKIE_FILE, default=default_file): str,
                vol.Optional(CONF_REFRESH_URL, default=_DEFAULT_REFRESH_URL): str,
            }
        )
        # noinspection PyTypeChecker
        return self.async_show_form(
            step_id=step_id,
            data_schema=data_schema,
            errors=errors,
        )

    async def async_step_esvitlo_auth(
        self, user_input: dict | None = None
    ) -> ConfigFlowResult:
        """Handle authentication step for E-Svitlo."""
        errors = {}

        if user_input is not None:
            LOGGER.debug("async_step_esvitlo_auth: User input received")

            provider = ESvitloProvider(
                user_name=user_input["username"],
                password=user_input["password"],
            )

            client = ESvitloClient(self.hass, provider)

            if await client.login():
                self.data["username"] = user_input["username"]
                self.data["password"] = user_input["password"]

                # noinspection PyTypeChecker
                return await self.async_step_esvitlo_account()

            errors["base"] = "invalid_auth"

        data_schema = vol.Schema(
            {
                vol.Required("username"): str,
                vol.Required("password"): str,
            }
        )

        description_placeholders = {"esvitlo_url": "https://sm.e-svitlo.com.ua/"}

        # noinspection PyTypeChecker
        return self.async_show_form(
            step_id="esvitlo_auth",
            data_schema=data_schema,
            errors=errors,
            description_placeholders=description_placeholders,
        )

    async def async_step_esvitlo_account(
        self, user_input: dict | None = None
    ) -> ConfigFlowResult:
        """Handle account/group selection for E-Svitlo."""
        if user_input is not None:
            self.data[CONF_ACCOUNT_ID] = user_input[CONF_ACCOUNT_ID]

            provider = ESvitloProvider(
                user_name=self.data["username"],
                password=self.data["password"],
            )
            client = ESvitloClient(self.hass, provider)
            accounts = await client.get_accounts() or []

            selected_acc = next(
                (
                    a
                    for a in accounts
                    if str(a.get("a")) == str(user_input[CONF_ACCOUNT_ID])
                ),
                None,
            )

            if selected_acc:
                self.data[CONF_ADDRESS_STR] = selected_acc.get("address")

            # noinspection PyTypeChecker
            return self.async_create_entry(title=NAME, data=self.data)

        provider = ESvitloProvider(
            user_name=self.data["username"],
            password=self.data["password"],
        )
        client = ESvitloClient(self.hass, provider)

        accounts = await client.get_accounts()
        if not accounts:
            # noinspection PyTypeChecker
            return self.async_abort(reason="no_accounts_found")

        options = {}
        for acc in accounts:
            label = f"{acc.get('address')} ({acc.get('ls')})"
            val = acc.get("a")
            options[val] = label

        if not options:
            # noinspection PyTypeChecker
            return self.async_abort(reason="no_accounts_found")

        # noinspection PyTypeChecker
        return self.async_show_form(
            step_id="esvitlo_account",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_ACCOUNT_ID, default=next(iter(options.keys()))
                    ): SelectSelector(
                        SelectSelectorConfig(
                            options=[
                                SelectOptionDict(value=str(k), label=v)
                                for k, v in options.items()
                            ],
                            mode=SelectSelectorMode.DROPDOWN,
                        )
                    ),
                }
            ),
        )
