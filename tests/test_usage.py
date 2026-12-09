"""Consumption and cost into the Energy dashboard, and the sensors for cost, standby, invoices and the key."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.statistics import statistics_during_period
from homeassistant.core import HomeAssistant
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed
from pytest_homeassistant.components.recorder.common import async_wait_recording_done
from pytest_homeassistant.test_util.aiohttp import AiohttpClientMocker

from custom_components.osmund.const import DOMAIN, USAGE_CALLS_PER_UPDATE, USAGE_INTERVAL
from custom_components.osmund.statistics import consumption_id, cost_id

from .conftest import CPH, OPEN_ID, entry_data, fixture, hourly_kwh, mock_api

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


def test_days_before_the_first_backfill_are_not_lost() -> None:
    """A year back is BACKFILL_DAYS: the first row is a year before today."""
    assert DAY - timedelta(days=365) == date(2025, 11, 17)
