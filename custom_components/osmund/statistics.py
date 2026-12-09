"""Consumption and cost as long-term statistics, for the Energy dashboard.

Readings arrive 14 to 43 hours after the hour, and a reading or a rated day can
change for a few days after that. A sensor's state cannot be dated back, so both
are imported as external statistics: one row per hour, dated when it applies.

A row carries a running `sum`. An import always rewrites everything from its
first row to the newest one, continuing from the sum of the last row before it,
so a late correction moves every later sum with it.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime, timedelta

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.models import StatisticData, StatisticMeanType, StatisticMetaData
from homeassistant.components.recorder.statistics import (
    async_add_external_statistics,
    get_last_statistics,
    statistics_during_period,
)
from homeassistant.const import UnitOfEnergy
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import EnergyConverter

from .const import DOMAIN

COST_UNIT = "DKK"


def _object_id(location_id: str) -> str:
    """A location id as a statistic's object id: lower case, `_` for `-`."""
    return location_id.lower().replace("-", "_")


def consumption_id(location_id: str) -> str:
    """The consumption statistic of a location. Permanent once anyone has imported it."""
    return f"{DOMAIN}:consumption_{_object_id(location_id)}"


def cost_id(location_id: str) -> str:
    """The cost statistic of a location. Permanent once anyone has imported it."""
    return f"{DOMAIN}:cost_{_object_id(location_id)}"


def consumption_metadata(location_id: str, name: str) -> StatisticMetaData:
    """kWh, summed: what the Energy dashboard reads as grid consumption."""
    return StatisticMetaData(
        mean_type=StatisticMeanType.NONE,
        has_sum=True,
        name=f"{name} consumption",
        source=DOMAIN,
        statistic_id=consumption_id(location_id),
        unit_class=EnergyConverter.UNIT_CLASS,
        unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
    )


def cost_metadata(location_id: str, name: str) -> StatisticMetaData:
    """Kroner with VAT, summed: what the Energy dashboard reads as the cost of that consumption."""
    return StatisticMetaData(
        mean_type=StatisticMeanType.NONE,
        has_sum=True,
        name=f"{name} cost",
        source=DOMAIN,
        statistic_id=cost_id(location_id),
        unit_class=None,
        unit_of_measurement=COST_UNIT,
    )


async def last_start(hass: HomeAssistant, statistic_id: str) -> datetime | None:
    """When the newest row of a statistic starts, or None before the first import."""
    rows = await get_instance(hass).async_add_executor_job(
        get_last_statistics, hass, 1, statistic_id, True, {"sum"}
    )
    found = rows.get(statistic_id)
    return dt_util.utc_from_timestamp(found[0]["start"]) if found else None


async def _sum_before(hass: HomeAssistant, statistic_id: str, moment: datetime) -> float:
    """The running sum of the last row before `moment`, or 0 when there is none."""
    # Most often the row is just before; a gap of more than a month is looked for once more.
    for back in (timedelta(days=40), timedelta(days=4000)):
        rows = await get_instance(hass).async_add_executor_job(
            statistics_during_period,
            hass,
            moment - back,
            moment,
            {statistic_id},
            "hour",
            None,
            {"sum"},
        )
        found = rows.get(statistic_id)
        if found:
            return float(found[-1].get("sum") or 0)
    return 0.0


async def async_import(
    hass: HomeAssistant,
    metadata: StatisticMetaData,
    points: Iterable[tuple[datetime, float]],
    since: datetime,
) -> int:
    """Rewrite a statistic from `since`: one row per point, each on the start of its hour.

    Points before `since` are left out. Returns how many rows were written.
    """
    since = dt_util.as_utc(since)
    running = await _sum_before(hass, metadata["statistic_id"], since)
    rows: list[StatisticData] = []
    for start, value in sorted((dt_util.as_utc(start), value) for start, value in points):
        if start < since:
            continue
        running += value
        rows.append(StatisticData(start=start, state=value, sum=running))
    if rows:
        async_add_external_statistics(hass, metadata, rows)
    return len(rows)
