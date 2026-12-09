"""The price sensors, and the calls it takes to keep them up to date."""

from __future__ import annotations

from datetime import date, datetime, timedelta

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.config_entries import SOURCE_REAUTH, ConfigEntryState
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from osmund import API_BASE
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed
from pytest_homeassistant.test_util.aiohttp import AiohttpClientMocker

from custom_components.osmund.const import DOMAIN, UPDATE_INTERVAL

from .conftest import CLOSED_ID, CPH, JSON, OPEN_ID, entry_data, fixture, mock_api, price_day

DAY = date(2026, 11, 17)
PRICES = f"/api/v1/locations/{OPEN_ID}/prices"
NOW = "sensor.hjem_electricity_price_now"


async def setup(hass: HomeAssistant) -> MockConfigEntry:
    entry = MockConfigEntry(domain=DOMAIN, data=entry_data())
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def advance(hass: HomeAssistant, freezer: FrozenDateTimeFactory, by: timedelta) -> None:
    freezer.tick(by)
    async_fire_time_changed(hass)
    # A scheduled refresh runs as a background task: wait for it too.
    await hass.async_block_till_done(wait_background_tasks=True)


async def test_the_price_now_today_lowest_and_highest(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, freezer: FrozenDateTimeFactory
) -> None:
    freezer.move_to(datetime(2026, 11, 17, 10, 20, tzinfo=CPH))
    mock_api(aioclient_mock, today=DAY)

    entry = await setup(hass)

    assert entry.state is ConfigEntryState.LOADED
    now = hass.states.get(NOW)
    assert now is not None
    assert float(now.state) == pytest.approx(1.10)
    assert now.attributes["unit_of_measurement"] == "DKK/kWh"
    assert now.attributes["start"] == "2026-11-17T10:00:00+01:00"
    assert len(now.attributes["today"]) == 24
    assert now.attributes["tomorrow"] == []
    assert now.attributes["tomorrow_valid"] is False
    assert float(hass.states.get("sensor.hjem_lowest_electricity_price_today").state) == pytest.approx(1.00)
    assert float(hass.states.get("sensor.hjem_highest_electricity_price_today").state) == pytest.approx(1.23)


async def test_one_device_per_location_with_access_keyed_on_its_id(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, freezer: FrozenDateTimeFactory
) -> None:
    freezer.move_to(datetime(2026, 11, 17, 10, 20, tzinfo=CPH))
    mock_api(aioclient_mock, today=DAY)

    entry = await setup(hass)

    devices = dr.async_get(hass)
    assert devices.async_get_device_by_identifier((DOMAIN, OPEN_ID), entry.entry_id) is not None
    assert devices.async_get_device_by_identifier((DOMAIN, CLOSED_ID), entry.entry_id) is None
    entity = er.async_get(hass).async_get(NOW)
    assert entity is not None
    assert entity.unique_id == f"{OPEN_ID}_price_now"
    # The location without access was never asked for its prices.
    assert not calls_to(aioclient_mock, f"/api/v1/locations/{CLOSED_ID}/prices")


async def test_without_the_label_scope_the_device_is_just_osmund(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, freezer: FrozenDateTimeFactory
) -> None:
    freezer.move_to(datetime(2026, 11, 17, 10, 20, tzinfo=CPH))
    locations = fixture("locations")
    locations["locations"][0]["label"] = None
    mock_api(aioclient_mock, today=DAY, locations=locations)

    await setup(hass)

    assert hass.states.get("sensor.osmund_electricity_price_now") is not None


async def test_the_price_moves_on_the_hour_without_a_call(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, freezer: FrozenDateTimeFactory
) -> None:
    freezer.move_to(datetime(2026, 11, 17, 10, 50, tzinfo=CPH))
    mock_api(aioclient_mock, today=DAY)
    await setup(hass)
    before = aioclient_mock.call_count

    await advance(hass, freezer, timedelta(minutes=11))

    assert float(hass.states.get(NOW).state) == pytest.approx(1.11)
    assert aioclient_mock.call_count == before


async def test_tomorrow_is_asked_for_only_from_13_and_today_only_once(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, freezer: FrozenDateTimeFactory
) -> None:
    freezer.move_to(datetime(2026, 11, 17, 12, 40, tzinfo=CPH))
    mock_api(aioclient_mock, today=DAY, tomorrow=price_day(DAY + timedelta(days=1), base=2.0))
    await setup(hass)
    assert calls_to(aioclient_mock, PRICES) == ["date=2026-11-17&resolution=PT1H"]

    await advance(hass, freezer, UPDATE_INTERVAL)

    # 13:10: tomorrow is fetched, today is not fetched again.
    assert calls_to(aioclient_mock, PRICES) == [
        "date=2026-11-17&resolution=PT1H",
        "date=2026-11-18&resolution=PT1H",
    ]
    now = hass.states.get(NOW)
    assert now.attributes["tomorrow_valid"] is True
    assert len(now.attributes["tomorrow"]) == 24

    await advance(hass, freezer, UPDATE_INTERVAL)

    # Both days held: the update reads only the locations.
    assert len(calls_to(aioclient_mock, PRICES)) == 2
    assert len(calls_to(aioclient_mock, "/api/v1/locations")) == 3


async def test_tomorrow_not_ready_is_asked_for_again_until_it_is(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, freezer: FrozenDateTimeFactory
) -> None:
    freezer.move_to(datetime(2026, 11, 17, 13, 5, tzinfo=CPH))
    mock_api(aioclient_mock, today=DAY)
    await setup(hass)
    assert hass.states.get(NOW).attributes["tomorrow_valid"] is False

    await advance(hass, freezer, UPDATE_INTERVAL)

    assert calls_to(aioclient_mock, PRICES).count("date=2026-11-18&resolution=PT1H") == 2


async def test_at_midnight_tomorrow_becomes_today_without_a_call(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, freezer: FrozenDateTimeFactory
) -> None:
    freezer.move_to(datetime(2026, 11, 17, 23, 40, tzinfo=CPH))
    mock_api(aioclient_mock, today=DAY, tomorrow=price_day(DAY + timedelta(days=1), base=2.0))
    await setup(hass)
    fetched = len(calls_to(aioclient_mock, PRICES))

    await advance(hass, freezer, UPDATE_INTERVAL)

    # 00:10 on the 18th: the price is the 18th's, read from what was held.
    assert float(hass.states.get(NOW).state) == pytest.approx(2.00)
    assert "date=2026-11-18&resolution=PT1H" not in calls_to(aioclient_mock, PRICES)[fetched:]


async def test_a_quarter_hour_meter_gets_quarter_hour_prices(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, freezer: FrozenDateTimeFactory
) -> None:
    freezer.move_to(datetime(2026, 11, 17, 10, 20, tzinfo=CPH))
    locations = fixture("locations")
    locations["locations"][0]["meterResolution"] = "PT15M"
    mock_api(aioclient_mock, today=DAY, locations=locations)
    aioclient_mock.clear_requests()
    aioclient_mock.get(f"{API_BASE}/api/v1/me", json=fixture("me"), headers=JSON)
    aioclient_mock.get(f"{API_BASE}/api/v1/locations", json=locations, headers=JSON)
    aioclient_mock.get(
        f"{API_BASE}{PRICES}",
        params={"date": "2026-11-17", "resolution": "PT15M"},
        json=price_day(DAY, resolution="PT15M"),
        headers=JSON,
    )

    await setup(hass)

    now = hass.states.get(NOW)
    assert now.attributes["start"] == "2026-11-17T10:15:00+01:00"
    assert now.attributes["resolution"] == "PT15M"
    assert len(now.attributes["today"]) == 96


async def test_a_key_that_stops_working_starts_a_reauth(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, freezer: FrozenDateTimeFactory
) -> None:
    freezer.move_to(datetime(2026, 11, 17, 10, 20, tzinfo=CPH))
    mock_api(aioclient_mock, today=DAY)
    entry = await setup(hass)
    aioclient_mock.clear_requests()
    aioclient_mock.get(f"{API_BASE}/api/v1/locations", status=401, json=fixture("error_401"), headers=JSON)

    await advance(hass, freezer, UPDATE_INTERVAL)

    flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert [flow["context"]["source"] for flow in flows] == [SOURCE_REAUTH]
    assert flows[0]["context"]["entry_id"] == entry.entry_id


async def test_a_key_without_the_prices_scope_does_not_set_up(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, freezer: FrozenDateTimeFactory
) -> None:
    freezer.move_to(datetime(2026, 11, 17, 10, 20, tzinfo=CPH))
    me = fixture("me")
    me["key"]["scopes"] = ["consumption:read"]
    mock_api(aioclient_mock, today=DAY, me=me)

    entry = await setup(hass)

    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert [f["context"]["source"] for f in hass.config_entries.flow.async_progress_by_handler(DOMAIN)] == [
        SOURCE_REAUTH
    ]


async def test_over_the_limit_the_held_prices_stay_and_it_waits(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, freezer: FrozenDateTimeFactory
) -> None:
    """The calls an hour are shared with the customer's other tools.

    A 429 is normal, and the price still holds.
    """
    freezer.move_to(datetime(2026, 11, 17, 10, 20, tzinfo=CPH))
    mock_api(aioclient_mock, today=DAY)
    entry = await setup(hass)
    aioclient_mock.clear_requests()
    aioclient_mock.get(
        f"{API_BASE}/api/v1/locations",
        status=429,
        json=fixture("error_429"),
        headers=JSON | {"Retry-After": "600"},
    )

    await advance(hass, freezer, UPDATE_INTERVAL)

    assert entry.runtime_data.prices.last_update_success is False
    assert float(hass.states.get(NOW).state) == pytest.approx(1.10)
    asked = aioclient_mock.call_count

    # The next poll would be in 30 minutes; Retry-After says 10. Five minutes in, nothing is asked.
    await advance(hass, freezer, timedelta(minutes=5))
    assert aioclient_mock.call_count == asked


async def test_a_location_that_loses_access_is_dropped_on_a_reload(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, freezer: FrozenDateTimeFactory
) -> None:
    freezer.move_to(datetime(2026, 11, 17, 10, 20, tzinfo=CPH))
    mock_api(aioclient_mock, today=DAY)
    await setup(hass)
    closed = fixture("locations")
    for location in closed["locations"]:
        location["apiAccess"] = "closed"
    aioclient_mock.clear_requests()
    mock_api(aioclient_mock, today=DAY, locations=closed)

    await advance(hass, freezer, UPDATE_INTERVAL)
    await hass.async_block_till_done()

    state = hass.states.get(NOW)
    assert state is None or state.state == STATE_UNAVAILABLE
    assert not calls_to(aioclient_mock, PRICES)


def calls_to(aioclient_mock: AiohttpClientMocker, path: str) -> list[str]:
    return [str(url.query_string) for _, url, _, _ in aioclient_mock.mock_calls if url.path == path]
