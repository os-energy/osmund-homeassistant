"""Consumption and cost into the Energy dashboard, and the sensors for cost, standby, invoices and the key."""

from __future__ import annotations

from collections.abc import Callable
from datetime import date, datetime, timedelta
from typing import Any

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.statistics import statistics_during_period
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from osmund import API_BASE
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed
from pytest_homeassistant.components.recorder.common import async_wait_recording_done
from pytest_homeassistant.test_util.aiohttp import AiohttpClientMocker, AiohttpClientMockResponse
from yarl import URL

from custom_components.osmund.const import DOMAIN, USAGE_CALLS_PER_UPDATE, USAGE_INTERVAL
from custom_components.osmund.statistics import consumption_id, cost_id

from .conftest import CPH, JSON, OPEN_ID, FakeUsage, entry_data, fixture, hourly_kwh, mock_api

DAY = date(2026, 11, 17)
USAGE_ROUTES = ("/consumption", "/costs/rated", "/standby", "/api/v1/invoices")


async def setup(hass: HomeAssistant) -> MockConfigEntry:
    entry = MockConfigEntry(domain=DOMAIN, data=entry_data())
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    await async_wait_recording_done(hass)
    return entry


async def next_hour(hass: HomeAssistant, freezer: FrozenDateTimeFactory, hours: int = 1) -> None:
    for _ in range(hours):
        freezer.tick(USAGE_INTERVAL)
        async_fire_time_changed(hass)
        # A scheduled refresh runs as a background task. Without waiting for it, the
        # next tick can come while it still runs, and that hour's update is lost.
        await hass.async_block_till_done(wait_background_tasks=True)
        await async_wait_recording_done(hass)


async def rows(hass: HomeAssistant, statistic_id: str) -> list[dict[str, Any]]:
    found = await get_instance(hass).async_add_executor_job(
        statistics_during_period,
        hass,
        datetime(2025, 1, 1, tzinfo=CPH),
        None,
        {statistic_id},
        "hour",
        None,
        {"state", "sum"},
    )
    return found.get(statistic_id, [])


def serve(aioclient_mock: AiohttpClientMocker, path: str, answer: Callable[[URL], tuple[int, Any]]) -> None:
    """Answer a route from `answer` at each call. Registered before mock_api, it comes first."""

    async def respond(method: str, url: URL, data: Any) -> AiohttpClientMockResponse:
        status, body = answer(url)
        return AiohttpClientMockResponse(method, url, status=status, json=body, headers=JSON)

    aioclient_mock.get(f"{API_BASE}{path}", side_effect=respond)


def failing(handler: Callable[..., Any], when: Callable[[], bool]) -> Callable[..., Any]:
    """A FakeUsage route that answers 500 while `when()` is true."""

    async def respond(method: str, url: URL, data: Any) -> AiohttpClientMockResponse:
        if when():
            return AiohttpClientMockResponse(method, url, status=500, json=fixture("error_500"), headers=JSON)
        return await handler(method, url, data)

    return respond


def usage_calls(aioclient_mock: AiohttpClientMocker) -> int:
    return sum(1 for _, url, _, _ in aioclient_mock.mock_calls if any(r in url.path for r in USAGE_ROUTES))


@pytest.fixture
def at_ten(freezer: FrozenDateTimeFactory) -> FrozenDateTimeFactory:
    freezer.move_to(datetime(2026, 11, 17, 10, 20, tzinfo=CPH))
    return freezer


async def test_a_first_setup_backfills_a_year_a_few_calls_an_hour(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, at_ten: FrozenDateTimeFactory
) -> None:
    mock_api(aioclient_mock, today=DAY)

    await setup(hass)

    # The first hour stops at its calls; nothing more is asked until the next.
    assert usage_calls(aioclient_mock) == USAGE_CALLS_PER_UPDATE

    await next_hour(hass, at_ten, hours=6)

    consumption = await rows(hass, consumption_id(OPEN_ID))
    first = datetime.fromtimestamp(consumption[0]["start"], CPH)
    last = datetime.fromtimestamp(consumption[-1]["start"], CPH)
    assert first == datetime(2025, 11, 17, tzinfo=CPH)
    # consumptionThrough is the 16th at midnight: the last hour is 23:00 on the 15th.
    assert last == datetime(2026, 11, 15, 23, tzinfo=CPH)
    # One row per hour, and the sum is the running total of every hour before.
    assert len(consumption) == 364 * 24
    expected = 0.0
    for row in consumption:
        expected += hourly_kwh(datetime.fromtimestamp(row["start"], CPH))
        assert row["sum"] == pytest.approx(expected)


async def test_after_the_backfill_an_hour_without_new_readings_costs_no_consumption_call(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, at_ten: FrozenDateTimeFactory
) -> None:
    mock_api(aioclient_mock, today=DAY)
    await setup(hass)
    await next_hour(hass, at_ten, hours=6)
    before = len([c for c in aioclient_mock.mock_calls if c[1].path.endswith("/consumption")])

    await next_hour(hass, at_ten)

    after = len([c for c in aioclient_mock.mock_calls if c[1].path.endswith("/consumption")])
    assert after == before


async def test_a_late_correction_moves_every_later_sum(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, at_ten: FrozenDateTimeFactory
) -> None:
    fake = mock_api(aioclient_mock, today=DAY)
    assert fake is not None
    await setup(hass)
    await next_hour(hass, at_ten, hours=6)
    before = {row["start"]: row for row in await rows(hass, consumption_id(OPEN_ID))}

    # The grid company corrects 08:00 on the 14th: 3 kWh more. It is read again in the next day's refresh.
    corrected = datetime(2026, 11, 14, 8, tzinfo=CPH)
    fake.kwh = lambda start: hourly_kwh(start) + (3.0 if start == corrected else 0.0)
    await next_hour(hass, at_ten, hours=14)

    after = {row["start"]: row for row in await rows(hass, consumption_id(OPEN_ID))}
    moment = corrected.timestamp()
    assert after[moment]["state"] == pytest.approx(before[moment]["state"] + 3.0)
    for start, row in after.items():
        shift = 3.0 if start >= moment else 0.0
        assert row["sum"] == pytest.approx(before[start]["sum"] + shift), datetime.fromtimestamp(start, CPH)


async def test_each_days_cost_per_kwh_is_a_statistic_on_its_midnight(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, at_ten: FrozenDateTimeFactory
) -> None:
    mock_api(aioclient_mock, today=DAY)
    await setup(hass)
    await next_hour(hass, at_ten, hours=6)

    cost = await rows(hass, cost_id(OPEN_ID))

    by_day = {datetime.fromtimestamp(row["start"], CPH): row for row in cost}
    assert by_day[datetime(2026, 11, 15, tzinfo=CPH)]["state"] == pytest.approx(11.5)
    assert all(moment.hour == 0 for moment in by_day)
    assert cost[-1]["sum"] == pytest.approx(sum(row["state"] for row in cost))


async def test_this_months_cost_with_subscriptions(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, at_ten: FrozenDateTimeFactory
) -> None:
    mock_api(aioclient_mock, today=DAY)
    await setup(hass)
    await next_hour(hass, at_ten, hours=6)

    state = hass.states.get("sensor.hjem_cost_this_month")

    # 1 to 15 November: 10.1 + ... + 11.5 kr per kWh charges, and 4 kr subscriptions a day.
    per_kwh = sum(round(10 + d / 10, 2) for d in range(1, 16))
    assert float(state.state) == pytest.approx(per_kwh + 4 * 15)
    assert state.attributes["unit_of_measurement"] == "DKK"
    assert state.attributes["days_rated"] == 15
    assert state.attributes["last_reset"] == "2026-11-01T00:00:00+01:00"


async def test_standby_is_the_latest_completed_month(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, at_ten: FrozenDateTimeFactory
) -> None:
    mock_api(aioclient_mock, today=DAY)
    await setup(hass)
    await next_hour(hass, at_ten, hours=6)

    newest = max(fixture("standby")["months"], key=lambda m: m["month"])
    state = hass.states.get("sensor.hjem_standby")
    assert float(state.state) == pytest.approx(newest["standbyKw"])
    assert state.attributes["month"] == newest["month"]


async def test_the_latest_invoice_with_its_lines_and_what_is_outstanding(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, at_ten: FrozenDateTimeFactory
) -> None:
    mock_api(aioclient_mock, today=DAY)
    await setup(hass)
    await next_hour(hass, at_ten, hours=6)

    invoices = fixture("invoices")["invoices"]
    detail = fixture("invoice")
    latest = hass.states.get("sensor.osmund_latest_invoice")
    assert float(latest.state) == pytest.approx(detail["total"]["incVat"])
    assert latest.attributes["number"] == detail["invoiceNo"]
    assert len(latest.attributes["lines"]) == len(detail["lines"])
    outstanding = hass.states.get("sensor.osmund_outstanding")
    assert float(outstanding.state) == pytest.approx(sum(i["outstanding"] for i in invoices))

    # The lines are read once: an unchanged newest invoice is not asked for again.
    await next_hour(hass, at_ten, hours=12)
    assert len([c for c in aioclient_mock.mock_calls if c[1].path.endswith("/invoices/F1234")]) == 1


@pytest.mark.usefixtures("at_ten")
async def test_the_key_says_when_it_expires(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    mock_api(aioclient_mock, today=DAY)
    await setup(hass)

    assert hass.states.get("sensor.osmund_key_expires").state == "2027-11-16T08:12:00+00:00"


async def test_a_key_with_only_prices_reads_nothing_else(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, at_ten: FrozenDateTimeFactory
) -> None:
    me = fixture("me")
    me["key"]["scopes"] = ["prices:read"]
    mock_api(aioclient_mock, today=DAY, me=me)

    await setup(hass)
    await next_hour(hass, at_ten, hours=3)

    assert usage_calls(aioclient_mock) == 0
    assert hass.states.get("sensor.hjem_cost_this_month") is None
    assert hass.states.get("sensor.hjem_standby") is None
    assert hass.states.get("sensor.osmund_latest_invoice") is None
    assert hass.states.get("sensor.hjem_electricity_price_now") is not None


@pytest.mark.usefixtures("at_ten")
async def test_a_failing_usage_read_never_takes_the_prices_down(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    mock_api(aioclient_mock, today=DAY, usage=False)
    aioclient_mock.get(
        f"https://api.osmundenergi.dk/api/v1/locations/{OPEN_ID}/consumption",
        status=500,
        json=fixture("error_500"),
        headers={"Content-Type": "application/json"},
    )

    entry = await setup(hass)

    assert entry.runtime_data.usage.last_update_success is False
    assert float(hass.states.get("sensor.hjem_electricity_price_now").state) == pytest.approx(1.10)


async def test_an_invoice_paid_after_it_was_read_shows_as_paid(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, at_ten: FrozenDateTimeFactory
) -> None:
    listed, detail = fixture("invoices"), fixture("invoice")
    for invoice in (listed["invoices"][0], detail):
        invoice.update(outstanding=detail["total"]["incVat"], paid=False)
    serve(aioclient_mock, "/api/v1/invoices/F1234", lambda _: (200, detail))
    serve(aioclient_mock, "/api/v1/invoices", lambda _: (200, listed))
    mock_api(aioclient_mock, today=DAY)
    await setup(hass)
    await next_hour(hass, at_ten, hours=6)
    assert float(hass.states.get("sensor.osmund_outstanding").state) == pytest.approx(827.98)

    # The customer pays: the list says so at the next read.
    for invoice in (listed["invoices"][0], detail):
        invoice.update(outstanding=0, paid=True)
    await next_hour(hass, at_ten, hours=7)

    assert float(hass.states.get("sensor.osmund_outstanding").state) == 0
    latest = hass.states.get("sensor.osmund_latest_invoice")
    assert latest.attributes["paid"] is True
    # The lines are still the ones read the first time, and were not asked for again.
    assert len(latest.attributes["lines"]) == len(detail["lines"])
    assert len([c for c in aioclient_mock.mock_calls if c[1].path.endswith("/invoices/F1234")]) == 1


async def test_a_new_customer_gets_the_cost_once_the_first_days_are_rated(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, at_ten: FrozenDateTimeFactory
) -> None:
    locations = fixture("locations")
    locations["locations"][0]["ratedThrough"] = None
    rated = FakeUsage(through=date(2025, 1, 1))
    serve(aioclient_mock, "/api/v1/locations", lambda _: (200, locations))
    aioclient_mock.get(f"{API_BASE}/api/v1/locations/{OPEN_ID}/costs/rated", side_effect=rated.rated)
    mock_api(aioclient_mock, today=DAY)
    await setup(hass)
    await next_hour(hass, at_ten, hours=6)
    assert await rows(hass, cost_id(OPEN_ID)) == []

    # While nothing is rated, the cost is not asked for every hour.
    def rated_calls() -> int:
        return len([c for c in aioclient_mock.mock_calls if c[1].path.endswith("/costs/rated")])

    before = rated_calls()
    await next_hour(hass, at_ten, hours=4)
    assert rated_calls() == before

    # The first days are rated.
    rated.through = date(2026, 11, 16)
    locations["locations"][0]["ratedThrough"] = "2026-11-16"
    await next_hour(hass, at_ten, hours=2)

    days = {datetime.fromtimestamp(row["start"], CPH).date() for row in await rows(hass, cost_id(OPEN_ID))}
    assert {date(2026, 11, d) for d in range(1, 17)} <= days
    assert max(days) == date(2026, 11, 16)
    assert float(hass.states.get("sensor.hjem_cost_this_month").state) > 0


async def test_what_an_update_read_before_it_failed_is_kept(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, at_ten: FrozenDateTimeFactory
) -> None:
    fake = FakeUsage(through=date(2026, 11, 15))
    aioclient_mock.get(
        f"{API_BASE}/api/v1/locations/{OPEN_ID}/costs/rated", side_effect=failing(fake.rated, lambda: True)
    )
    mock_api(aioclient_mock, today=DAY)
    entry = await setup(hass)

    # The second hour reads the last consumption and the standby, then the cost fails.
    await next_hour(hass, at_ten)

    assert entry.runtime_data.usage.last_update_success is False
    newest = max(fixture("standby")["months"], key=lambda m: m["month"])
    assert float(hass.states.get("sensor.hjem_standby").state) == pytest.approx(newest["standbyKw"])


async def test_this_months_cost_never_shows_last_months(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, freezer: FrozenDateTimeFactory
) -> None:
    freezer.move_to(datetime(2026, 11, 30, 10, 20, tzinfo=CPH))
    broken = {"now": False}
    # The first call of the first update in December is the day's standby.
    serve(
        aioclient_mock,
        f"/api/v1/locations/{OPEN_ID}/standby",
        lambda _: (500, fixture("error_500")) if broken["now"] else (200, fixture("standby")),
    )
    mock_api(aioclient_mock, today=date(2026, 11, 30))
    await setup(hass)
    await next_hour(hass, freezer, hours=6)
    assert hass.states.get("sensor.hjem_cost_this_month").attributes["last_reset"].startswith("2026-11-01")

    # The first update in December fails on its first call: November's total is not December's.
    broken["now"] = True
    await next_hour(hass, freezer, hours=8)
    assert hass.states.get("sensor.hjem_cost_this_month").state == STATE_UNAVAILABLE

    broken["now"] = False
    await next_hour(hass, freezer)
    state = hass.states.get("sensor.hjem_cost_this_month")
    assert float(state.state) == 0
    assert state.attributes["last_reset"] == "2026-12-01T00:00:00+01:00"


async def test_a_new_invoice_without_its_lines_yet_does_not_fail_the_update(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, at_ten: FrozenDateTimeFactory
) -> None:
    lines = {"there": False}
    detail = fixture("invoice")
    serve(
        aioclient_mock,
        "/api/v1/invoices/F1234",
        lambda _: (200, detail) if lines["there"] else (404, fixture("error_404")),
    )
    mock_api(aioclient_mock, today=DAY)
    entry = await setup(hass)
    await next_hour(hass, at_ten, hours=6)

    assert entry.runtime_data.usage.last_update_success is True
    latest = hass.states.get("sensor.osmund_latest_invoice")
    assert float(latest.state) == pytest.approx(detail["total"]["incVat"])
    assert latest.attributes["lines"] == []

    # The lines are asked for again at the next read of the list.
    lines["there"] = True
    await next_hour(hass, at_ten, hours=7)
    assert len(hass.states.get("sensor.osmund_latest_invoice").attributes["lines"]) == len(detail["lines"])


async def test_invoices_are_not_asked_for_while_no_location_has_access(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, at_ten: FrozenDateTimeFactory
) -> None:
    locations = fixture("locations")
    for location in locations["locations"]:
        location["apiAccess"] = "closed"
    serve(aioclient_mock, "/api/v1/invoices", lambda _: (403, fixture("error_403")))
    mock_api(aioclient_mock, today=DAY, locations=locations)
    entry = await setup(hass)
    await next_hour(hass, at_ten, hours=3)

    assert entry.runtime_data.usage.last_update_success is True
    assert len([c for c in aioclient_mock.mock_calls if c[1].path == "/api/v1/invoices"]) == 1
    assert hass.states.get("sensor.osmund_outstanding").state == STATE_UNAVAILABLE


async def test_the_statistics_are_imported_with_every_usage_sensor_disabled(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    at_ten: FrozenDateTimeFactory,
    entity_registry: er.EntityRegistry,
) -> None:
    mock_api(aioclient_mock, today=DAY)
    await setup(hass)
    for entity_id in (
        "sensor.hjem_standby",
        "sensor.hjem_cost_this_month",
        "sensor.osmund_latest_invoice",
        "sensor.osmund_outstanding",
    ):
        entity_registry.async_update_entity(entity_id, disabled_by=er.RegistryEntryDisabler.USER)
    await hass.async_block_till_done()

    await next_hour(hass, at_ten, hours=6)

    # The year back is read in full, though no sensor shows it.
    assert len(await rows(hass, consumption_id(OPEN_ID))) == 364 * 24


def test_days_before_the_first_backfill_are_not_lost() -> None:
    """A year back is BACKFILL_DAYS: the first row is a year before today."""
    assert DAY - timedelta(days=365) == date(2025, 11, 17)
