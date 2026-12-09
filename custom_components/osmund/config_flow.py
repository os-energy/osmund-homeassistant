"""Set up Osmund with a personal key from My page, and replace it when it stops working."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import probatio
from homeassistant.config_entries import ConfigFlow, ConfigFlowResult
from homeassistant.const import CONF_API_KEY
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import TextSelector, TextSelectorConfig, TextSelectorType
from osmund import (
    KEY_PREFIX,
    SCOPE_PRICES,
    OsmundAccessError,
    OsmundAuthError,
    OsmundClient,
    OsmundError,
    OsmundScopeError,
    OsmundUnavailableError,
)

from .const import DOCS_URL, DOMAIN, KEY_URL, LOGGER, USER_AGENT
from .coordinator import has_access

KEY_SCHEMA = probatio.Schema(
    {probatio.Required(CONF_API_KEY): TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))}
)
PLACEHOLDERS = {"key_url": KEY_URL, "docs_url": DOCS_URL}


class OsmundConfigFlow(ConfigFlow, domain=DOMAIN):
    """One entry, with one key: My page has one active key at a time."""

    VERSION = 1

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Ask for the key, and check it against the API before saving it."""
        errors: dict[str, str] = {}
        if user_input is not None:
            key = user_input[CONF_API_KEY].strip()
            errors, account_id = await self._check(key)
            if not errors:
                # The account is the entry's unique id: a new key must belong to it.
                await self.async_set_unique_id(account_id)
                return self.async_create_entry(title="Osmund", data={CONF_API_KEY: key})
        return self.async_show_form(
            step_id="user", data_schema=KEY_SCHEMA, errors=errors, description_placeholders=PLACEHOLDERS
        )

    async def async_step_reauth(self, entry_data: Mapping[str, Any]) -> ConfigFlowResult:
        """The key stopped working (expired, revoked) or cannot read prices."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Ask for a new key, and accept only one of the same account."""
        errors: dict[str, str] = {}
        if user_input is not None:
            key = user_input[CONF_API_KEY].strip()
            errors, account_id = await self._check(key)
            if not errors:
                await self.async_set_unique_id(account_id)
                self._abort_if_unique_id_mismatch(reason="wrong_account")
                return self.async_update_reload_and_abort(
                    self._get_reauth_entry(), data_updates={CONF_API_KEY: key}
                )
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=KEY_SCHEMA,
            errors=errors,
            description_placeholders=PLACEHOLDERS,
        )

    async def _check(self, key: str) -> tuple[dict[str, str], str | None]:
        """The form's errors for a key, and the account it belongs to.

        No errors when the key can read the prices of a location.
        """
        if not key.startswith(KEY_PREFIX):
            return {CONF_API_KEY: "invalid_format"}, None
        client = OsmundClient(async_get_clientsession(self.hass), key, user_agent=USER_AGENT)
        try:
            me = await client.me()
            locations = await client.locations()
        except OsmundError as err:
            return {"base": _form_error(err)}, None
        except Exception:
            LOGGER.exception("Unexpected error while checking an Osmund key")
            return {"base": "unknown"}, None
        if me.account is None:
            # The API sends the account with every key; without it a new key
            # cannot be checked against the setup.
            return {"base": "cannot_connect"}, None
        if SCOPE_PRICES not in me.key.scopes:
            return {"base": "missing_scope"}, None
        if not any(has_access(location) for location in locations):
            return {"base": "no_access"}, None
        return {}, me.account.id


def _form_error(err: OsmundError) -> str:
    """The form's error for an API error."""
    if isinstance(err, OsmundAuthError):
        return "invalid_auth"
    if isinstance(err, OsmundScopeError):
        return "missing_scope"
    if isinstance(err, OsmundAccessError):
        return "no_access"
    if isinstance(err, OsmundUnavailableError):
        return "unavailable"
    return "cannot_connect"
