"""Shared test setup.

Every answer the tests serve is built from the examples in the public API
document (tests/fixtures, written by scripts/fixtures_from_openapi.py) or
made up here. Nothing comes from a real account.
"""

from __future__ import annotations

import copy
import json
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from homeassistant.const import CONF_API_KEY
from osmund import API_BASE
from pytest_homeassistant.test_util.aiohttp import (
    AiohttpClientMocker,
    AiohttpClientMockResponse,
)
from yarl import URL

from custom_components.osmund.const import DOMAIN

FIXTURES = Path(__file__).parent / "fixtures"
CPH = ZoneInfo("Europe/Copenhagen")
JSON = {"Content-Type": "application/json"}

KEY = "osm_4f9Kx2Qa_test_only_not_a_real_key"
# The two locations of the documented example: one with access, one without.
OPEN_ID = "0192f3a1-7c2e-7b1a-9d3e-2f6a8c1e4b10"
CLOSED_ID = "0192f3a1-9a41-7d02-8c11-5b7e3d2f6a22"
# The account of the documented example of GET /api/v1/me.
ACCOUNT_ID = "94d922d1-fcc9-5571-b97c-e7e7d1aca4c7"


@pytest.fixture
def mock_recorder_before_hass(async_test_recorder: object) -> None:
    """Prepare the recorder before hass starts, as Home Assistant's own tests do."""


@pytest.fixture(autouse=True)
def auto_recorder(recorder_mock: object) -> None:
    """An in-memory recorder: the integration writes consumption and cost as statistics."""


def fixture(name: str) -> Any:
    """A documented example answer, as a fresh copy."""
    return copy.deepcopy(json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8")))


def price_day(
    day: date, base: float = 1.0, resolution: str = "PT1H", complete: bool = True
) -> dict[str, Any]:
    """A whole Danish day of made-up prices: the hour h costs base + h / 100 kr with VAT."""
    answer = fixture("prices")
    template = answer["intervals"][0]
    start = datetime(day.year, day.month, day.day, tzinfo=CPH)
    step = timedelta(minutes=15) if resolution == "PT15M" else timedelta(hours=1)
    intervals = []
    moment = start
    while moment.date() == day:
        # Step in UTC, so a day with a clock change keeps its 23 or 25 hours.
        end = (moment.astimezone(ZoneInfo("UTC")) + step).astimezone(CPH)
        total = round(base + moment.hour / 100 + moment.minute / 10000, 5)
        interval = copy.deepcopy(template)
        interval.update(
            start=moment.isoformat(),
            end=end.isoformat(),
            totalIncVat=total,
            totalExVat=round(total / 1.25, 5),
            spot=round(total / 2, 5),
        )
        intervals.append(interval)
        moment = end
    answer.update(
        date=day.isoformat(),
        resolution=resolution,
        intervals=intervals,
        complete=complete,
        reason=None if complete else "not_ready",
    )
    return answer


def not_ready(day: date) -> dict[str, Any]:
    """A day that cannot be priced yet: tomorrow before the prices arrive."""
    answer = price_day(day, complete=False)
    answer["intervals"] = []
    return answer


def mock_api(
    aioclient_mock: AiohttpClientMocker,
    *,
    today: date,
    tomorrow: dict[str, Any] | None = None,
    me: dict[str, Any] | None = None,
    locations: dict[str, Any] | None = None,
    usage: bool = True,
) -> FakeUsage | None:
    """Serve /me, /locations, the price days of the open location, and its usage routes."""
    aioclient_mock.get(f"{API_BASE}/api/v1/me", json=me or fixture("me"), headers=JSON)
    aioclient_mock.get(f"{API_BASE}/api/v1/locations", json=locations or fixture("locations"), headers=JSON)
    prices = f"{API_BASE}/api/v1/locations/{OPEN_ID}/prices"
    aioclient_mock.get(prices, params={"date": today.isoformat()}, json=price_day(today), headers=JSON)
    following = today + timedelta(days=1)
    aioclient_mock.get(
        prices,
        params={"date": following.isoformat()},
        json=tomorrow if tomorrow is not None else not_ready(following),
        headers=JSON,
    )
    # The documented example's consumptionThrough is the 16th at midnight: readings through the 15th.
    return mock_usage(aioclient_mock, through=date(2026, 11, 15)) if usage else None


def hourly_kwh(start: datetime) -> float:
    """Made-up consumption: the hour h uses 0.5 + h / 100 kWh."""
    return round(0.5 + start.astimezone(CPH).hour / 100, 3)


class FakeUsage:
    """Answers the consumption and cost routes for whatever range is asked, from made-up numbers.

    `kwh` and `day_cost` can be changed between updates, to play a late correction.
    """

    def __init__(self, through: date) -> None:
        """Readings and rated days exist up to and including `through`."""
        self.through = through
        self.kwh = hourly_kwh
        self.day_cost = lambda day: round(10 + day.day / 10, 2)

    async def consumption(self, method: str, url: URL, data: Any) -> AiohttpClientMockResponse:
        first = date.fromisoformat(url.query["from"])
        last = min(date.fromisoformat(url.query["to"]), self.through)
        values = []
        moment = datetime(first.year, first.month, first.day, tzinfo=CPH)
        while moment.date() <= last:
            end = (moment.astimezone(ZoneInfo("UTC")) + timedelta(hours=1)).astimezone(CPH)
            values.append({"start": moment.isoformat(), "end": end.isoformat(), "kwh": self.kwh(moment)})
            moment = end
        answer = fixture("consumption") | {
            "from": first.isoformat(),
            "to": url.query["to"],
            "resolution": "PT1H",
            "values": values,
            "totalKwh": round(sum(v["kwh"] for v in values), 3),
        }
        return AiohttpClientMockResponse(method, url, json=answer, headers=JSON)

    async def rated(self, method: str, url: URL, data: Any) -> AiohttpClientMockResponse:
        month = url.query["month"]
        answer = fixture("costs_rated")
        template = answer["days"][0]
        days = []
        day = date.fromisoformat(f"{month}-01")
        while day.strftime("%Y-%m") == month and day <= self.through:
            row = copy.deepcopy(template)
            cost = self.day_cost(day)
            row.update(date=day.isoformat(), kwh=20.0, incVat=cost, exVat=round(cost / 1.25, 2))
            row["totalWithSubscriptions"] = {
                "exVat": round((cost + 4) / 1.25, 2),
                "incVat": round(cost + 4, 2),
            }
            days.append(row)
            day += timedelta(days=1)
        total = round(sum(d["incVat"] for d in days), 2)
        answer.update(
            month=month,
            days=days,
            daysWithData=len(days),
            totalKwh=20.0 * len(days),
            total={"exVat": round(total / 1.25, 2), "incVat": total},
            totalWithSubscriptions={
                "exVat": round((total + 4 * len(days)) / 1.25, 2),
                "incVat": round(total + 4 * len(days), 2),
            },
        )
        return AiohttpClientMockResponse(method, url, json=answer, headers=JSON)


def mock_usage(aioclient_mock: AiohttpClientMocker, through: date) -> FakeUsage:
    """Serve consumption, standby, rated cost and invoices for the open location."""
    fake = FakeUsage(through)
    base = f"{API_BASE}/api/v1/locations/{OPEN_ID}"
    aioclient_mock.get(f"{base}/consumption", side_effect=fake.consumption)
    aioclient_mock.get(f"{base}/costs/rated", side_effect=fake.rated)
    aioclient_mock.get(f"{base}/standby", json=fixture("standby"), headers=JSON)
    aioclient_mock.get(f"{API_BASE}/api/v1/invoices/F1234", json=fixture("invoice"), headers=JSON)
    aioclient_mock.get(f"{API_BASE}/api/v1/invoices", json=fixture("invoices"), headers=JSON)
    return fake


def calls(aioclient_mock: AiohttpClientMocker, path: str) -> list[str]:
    """The calls made to one route, as their query strings."""
    return [str(url.query_string) for _, url, _, _ in aioclient_mock.mock_calls if url.path == path]


def entry_data() -> dict[str, Any]:
    """What a set-up entry holds."""
    return {CONF_API_KEY: KEY}


__all__ = ["ACCOUNT_ID", "CLOSED_ID", "CPH", "DOMAIN", "JSON", "KEY", "OPEN_ID"]
