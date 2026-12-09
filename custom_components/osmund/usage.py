"""Consumption, cost, standby and invoices: read once an hour, and only what is new."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, override

from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util
from osmund import (
    SCOPE_CONSUMPTION,
    SCOPE_COSTS,
    Invoice,
    Location,
    OsmundAccessError,
    OsmundClient,
    OsmundError,
    OsmundNotFoundError,
    OsmundScopeError,
    RatedMonth,
    StandbyMonth,
)

from . import statistics
from .const import (
    BACKFILL_DAYS,
    CONSUMPTION_DAYS_PER_CALL,
    DANISH_TIME_ZONE,
    DOMAIN,
    INVOICES_EVERY,
    LOGGER,
    REFRESH_DAYS,
    USAGE_CALLS_PER_UPDATE,
    USAGE_INTERVAL,
)
from .coordinator import OsmundCoordinator, danish_now, has_access, update_error

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry

CPH = dt_util.get_time_zone(DANISH_TIME_ZONE)


@dataclass(slots=True)
class UsageData:
    """What the usage sensors show."""

    # Per location: this month's rated cost.
    month_cost: dict[str, RatedMonth] = field(default_factory=dict)
    # Per location: the latest completed month's standby.
    standby: dict[str, StandbyMonth] = field(default_factory=dict)
    # Newest first; the newest carries its lines.
    invoices: list[Invoice] = field(default_factory=list)


class OutOfCalls(Exception):
    """This update has used its calls; the rest waits for the next."""


def _midnight(day: date) -> datetime:
    """The start of a Danish day."""
    return datetime(day.year, day.month, day.day, tzinfo=CPH)


def _month(day: date) -> str:
    return f"{day.year:04d}-{day.month:02d}"


def _months(first: date, last: date) -> list[str]:
    """Every month from `first`'s to `last`'s, oldest first."""
    months, year, month = [], first.year, first.month
    while (year, month) <= (last.year, last.month):
        months.append(f"{year:04d}-{month:02d}")
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)
    return months


class OsmundUsageCoordinator(DataUpdateCoordinator[UsageData]):
    """Reads what changes a few times a day, on top of the locations the price coordinator holds."""

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: ConfigEntry,
        client: OsmundClient,
        prices: OsmundCoordinator,
    ) -> None:
        """No call of its own for the locations: the price coordinator has them."""
        super().__init__(
            hass,
            LOGGER,
            config_entry=config_entry,
            name=f"{DOMAIN}_usage",
            update_interval=USAGE_INTERVAL,
        )
        self.client = client
        self.prices = prices
        self._calls_left = 0
        # Scopes the key turned out not to have, though /me said it had: not asked again.
        self._refused: set[str] = set()
        # The Danish day each daily refresh last ran, per location.
        self._consumption_refreshed: dict[str, date] = {}
        self._cost_refreshed: dict[str, date] = {}
        self._standby_read: dict[str, date] = {}
        self._invoices_read: datetime | None = None
        # How far a backfill got where nothing was imported yet (no readings that far back).
        self._consumption_next: dict[str, date] = {}
        self._cost_next: dict[str, date] = {}

    @property
    def invoices_known(self) -> bool:
        """Whether the invoices have been read at least once."""
        return self._invoices_read is not None

    def has_scope(self, scope: str) -> bool:
        """Whether the key may read `scope`, as far as is known."""
        key = self.prices.key
        return key is not None and scope in key.scopes and scope not in self._refused

    def _call(self) -> None:
        """Count one call, or stop this update when they are used."""
        if self._calls_left <= 0:
            raise OutOfCalls
        self._calls_left -= 1

    @override
    async def _async_update_data(self) -> UsageData:
        """Read what is new for every location with access, within this update's calls."""
        held = self.data if self.data is not None else UsageData()
        data = UsageData(month_cost=dict(held.month_cost), standby=dict(held.standby), invoices=held.invoices)
        if self.prices.data is None:
            return data
        self._calls_left = USAGE_CALLS_PER_UPDATE
        now = danish_now()

        try:
            for location in self.prices.data.locations.values():
                if not has_access(location):
                    continue
                try:
                    await self._location(location, data, now)
                except OsmundAccessError:
                    continue
            if self.has_scope(SCOPE_COSTS):
                await self._invoices(data, now)
        except OutOfCalls:
            LOGGER.debug("Used this hour's calls; the rest is read in the next update")
        except OsmundError as err:
            # What this update read before the error is kept: its "read today" marks are set,
            # so it would not be read again today. The sensors are told, also when the update
            # before failed too, which Home Assistant does not tell them.
            self.data = data
            self.async_update_listeners()
            raise update_error(err) from err
        return data

    async def _location(self, location: Location, data: UsageData, now: datetime) -> None:
        """Consumption and standby, then cost, for one location."""
        if self.has_scope(SCOPE_CONSUMPTION):
            try:
                await self._consumption(location, now)
                await self._standby(location, data, now)
            except OsmundScopeError:
                self._refused.add(SCOPE_CONSUMPTION)
        if self.has_scope(SCOPE_COSTS):
            try:
                await self._cost(location, data, now)
            except OsmundScopeError:
                self._refused.add(SCOPE_COSTS)

    async def _consumption(self, location: Location, now: datetime) -> None:
        """Import the hours that are new, and once a day the last REFRESH_DAYS again."""
        if location.consumption_through is None:
            return
        today = now.date()
        refresh = self._consumption_refreshed.get(location.id) != today
        newest = await statistics.last_start(self.hass, statistics.consumption_id(location.id))

        if newest is None:
            first = self._consumption_next.get(location.id, today - timedelta(days=BACKFILL_DAYS))
        else:
            next_hour = newest + timedelta(hours=1)
            if next_hour >= location.consumption_through and not refresh:
                return
            first = next_hour.astimezone(CPH).date()
            if refresh:
                first = min(first, today - timedelta(days=REFRESH_DAYS))

        # consumptionThrough is where the readings END: at midnight, the last day is the one before.
        last = (location.consumption_through - timedelta(seconds=1)).astimezone(CPH).date()
        points: list[tuple[datetime, float]] = []
        day = first
        try:
            while day <= last:
                chunk_end = min(day + timedelta(days=CONSUMPTION_DAYS_PER_CALL - 1), last)
                self._call()
                readings = await self.client.consumption(location.id, day, chunk_end)
                points.extend((r.start, r.kwh) for r in readings if r.kwh is not None)
                day = chunk_end + timedelta(days=1)
                if newest is None and not points:
                    self._consumption_next[location.id] = day
            self._consumption_refreshed[location.id] = today
        finally:
            # One import per update: the recorder writes in the background, and a
            # second import would read the sum before the first is written.
            if points:
                await statistics.async_import(
                    self.hass,
                    statistics.consumption_metadata(location.id, location.label or "Osmund"),
                    points,
                    _midnight(first),
                )

    async def _cost(self, location: Location, data: UsageData, now: datetime) -> None:
        """This month's cost for the sensor; each day's cost per kWh into the statistic."""
        today = now.date()
        refresh = self._cost_refreshed.get(location.id) != today
        newest = await statistics.last_start(self.hass, statistics.cost_id(location.id))

        # The backfill never moves past last month: a day there can still be rated.
        last_month = (today.replace(day=1) - timedelta(days=1)).replace(day=1)
        if newest is None:
            first = self._cost_next.get(location.id, today - timedelta(days=BACKFILL_DAYS))
            # Nothing rated yet: after the backfill, ask again once a day, or when a day is rated.
            rated_through = location.rated_through
            if (
                first >= last_month
                and not refresh
                and location.id in data.month_cost
                and (rated_through is None or rated_through < last_month)
            ):
                return
        else:
            newest_day = newest.astimezone(CPH).date()
            moved = location.rated_through is not None and location.rated_through > newest_day
            if not (moved or refresh or location.id not in data.month_cost):
                return
            first = newest_day
            if refresh:
                # This month and the last: a day can be rated again without moving ratedThrough.
                first = min(first, today.replace(day=1) - timedelta(days=1))
        first = first.replace(day=1)

        points: list[tuple[datetime, float]] = []
        try:
            for month in _months(first, today):
                self._call()
                rated = await self.client.rated_cost(location.id, month)
                if month == _month(today):
                    data.month_cost[location.id] = rated
                points.extend(
                    (_midnight(day.day), day.inc_vat) for day in rated.days if day.inc_vat is not None
                )
                month_start = date.fromisoformat(f"{month}-01")
                if newest is None and not points and month_start < last_month:
                    self._cost_next[location.id] = (month_start + timedelta(days=31)).replace(day=1)
            self._cost_refreshed[location.id] = today
        finally:
            if points:
                await statistics.async_import(
                    self.hass,
                    statistics.cost_metadata(location.id, location.label or "Osmund"),
                    points,
                    _midnight(first),
                )

    async def _standby(self, location: Location, data: UsageData, now: datetime) -> None:
        """The latest completed month, once a day."""
        if self._standby_read.get(location.id) == now.date():
            return
        self._call()
        # The library keeps the API's order; the latest month is the last after sorting.
        months = sorted(await self.client.standby(location.id), key=lambda m: m.month)
        if months:
            data.standby[location.id] = months[-1]
        self._standby_read[location.id] = now.date()

    async def _invoices(self, data: UsageData, now: datetime) -> None:
        """The invoice list every INVOICES_EVERY; the newest invoice's lines when it is new."""
        if self._invoices_read is not None and now - self._invoices_read < INVOICES_EVERY:
            return
        try:
            self._call()
            invoices = await self.client.invoices()
            if invoices:
                newest = invoices[0]
                known = data.invoices[0] if data.invoices else None
                if known is not None and known.invoice_no == newest.invoice_no and known.lines:
                    # The list has what changes, such as paid and outstanding; the lines do not change.
                    invoices[0] = replace(newest, lines=known.lines)
                else:
                    self._call()
                    try:
                        invoices[0] = await self.client.invoice(newest.invoice_no)
                    except OsmundNotFoundError:
                        # The list can name an invoice before its lines exist: they are asked
                        # for again at the next read of the list.
                        LOGGER.debug("Invoice %s has no lines yet", newest.invoice_no)
        except OsmundScopeError, OsmundAccessError:
            # OsmundAccessError: no location has API access, so there are no invoices to
            # read. A location that gains access reloads the entry, which asks again.
            self._refused.add(SCOPE_COSTS)
            return
        data.invoices = invoices
        self._invoices_read = now
