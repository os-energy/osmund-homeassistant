"""Setting up with a key, and replacing it when it stops working."""

from __future__ import annotations

from typing import Any

import pytest
from homeassistant.config_entries import SOURCE_USER
from homeassistant.const import CONF_API_KEY
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from osmund import API_BASE
from pytest_homeassistant.common import MockConfigEntry
from pytest_homeassistant.test_util.aiohttp import AiohttpClientMocker

from custom_components.osmund.const import DOMAIN

from .conftest import ACCOUNT_ID, JSON, KEY, entry_data, fixture

ME = f"{API_BASE}/api/v1/me"
LOCATIONS = f"{API_BASE}/api/v1/locations"


def serve(
    aioclient_mock: AiohttpClientMocker, me: Any = None, locations: Any = None, **me_kwargs: Any
) -> None:
    if me_kwargs:
        aioclient_mock.get(ME, **me_kwargs)
    else:
        aioclient_mock.get(ME, json=me or fixture("me"), headers=JSON)
    aioclient_mock.get(LOCATIONS, json=locations or fixture("locations"), headers=JSON)


async def start(hass: HomeAssistant) -> dict[str, Any]:
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"
    return result


async def submit(hass: HomeAssistant, flow: dict[str, Any], key: str = KEY) -> dict[str, Any]:
    return await hass.config_entries.flow.async_configure(flow["flow_id"], {CONF_API_KEY: key})


async def test_a_good_key_creates_the_entry_for_its_account(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    serve(aioclient_mock)

    result = await submit(hass, await start(hass), f"  {KEY}  ")

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Osmund"
    # Trimmed, and the account is what a new key is checked against.
    assert result["data"] == {CONF_API_KEY: KEY}
    assert result["result"].unique_id == ACCOUNT_ID


async def test_something_that_is_not_a_key_never_reaches_the_api(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    result = await submit(hass, await start(hass), "not-a-key")

    assert result["errors"] == {CONF_API_KEY: "invalid_format"}
    assert aioclient_mock.call_count == 0


@pytest.mark.parametrize(
    ("me_kwargs", "error"),
    [
        ({"status": 401, "json": fixture("error_401"), "headers": JSON}, "invalid_auth"),
        ({"status": 429, "json": fixture("error_429"), "headers": JSON}, "unavailable"),
        ({"status": 503, "json": fixture("error_503"), "headers": JSON}, "unavailable"),
        ({"status": 500, "json": fixture("error_500"), "headers": JSON}, "cannot_connect"),
        ({"exc": TimeoutError()}, "cannot_connect"),
    ],
)
async def test_a_key_the_api_does_not_accept_shows_why_and_can_be_retried(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, me_kwargs: dict[str, Any], error: str
) -> None:
    serve(aioclient_mock, **me_kwargs)
    flow = await start(hass)

    result = await submit(hass, flow)
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": error}

    aioclient_mock.clear_requests()
    serve(aioclient_mock)
    assert (await submit(hass, flow))["type"] is FlowResultType.CREATE_ENTRY


async def test_a_key_that_cannot_read_prices_is_refused(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    me = fixture("me")
    me["key"]["scopes"] = ["consumption:read"]
    serve(aioclient_mock, me=me)

    result = await submit(hass, await start(hass))

    assert result["errors"] == {"base": "missing_scope"}


async def test_a_key_without_an_account_is_refused(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """The API sends the account with every key; without it a new key could not be checked later."""
    me = fixture("me")
    del me["account"]
    serve(aioclient_mock, me=me)

    result = await submit(hass, await start(hass))

    assert result["errors"] == {"base": "cannot_connect"}


async def test_a_customer_with_no_location_with_access_is_told_so(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    locations = fixture("locations")
    for location in locations["locations"]:
        location["apiAccess"] = "closed"
    serve(aioclient_mock, locations=locations)

    result = await submit(hass, await start(hass))

    assert result["errors"] == {"base": "no_access"}


async def test_only_one_entry(hass: HomeAssistant) -> None:
    MockConfigEntry(domain=DOMAIN, data=entry_data()).add_to_hass(hass)

    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "single_instance_allowed"


async def test_reauth_takes_a_new_key_of_the_same_account(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN, unique_id=ACCOUNT_ID, data=entry_data() | {CONF_API_KEY: "osm_old"}
    )
    entry.add_to_hass(hass)
    serve(aioclient_mock)

    flow = await entry.start_reauth_flow(hass)
    assert flow["step_id"] == "reauth_confirm"
    result = await submit(hass, flow)

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert entry.data[CONF_API_KEY] == KEY


async def test_reauth_refuses_a_key_of_another_account(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="another-account",
        data=entry_data() | {CONF_API_KEY: "osm_old"},
    )
    entry.add_to_hass(hass)
    serve(aioclient_mock)

    result = await submit(hass, await entry.start_reauth_flow(hass))

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "wrong_account"
    assert entry.data[CONF_API_KEY] == "osm_old"


async def test_reauth_shows_a_bad_key_and_keeps_the_form(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    entry = MockConfigEntry(domain=DOMAIN, unique_id=ACCOUNT_ID, data=entry_data())
    entry.add_to_hass(hass)
    serve(aioclient_mock, status=401, json=fixture("error_401"), headers=JSON)

    result = await submit(hass, await entry.start_reauth_flow(hass))

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "invalid_auth"}
