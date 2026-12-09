"""Reads the Osmund API on a call budget and keeps the price days it has."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, override

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util
from osmund import (
    API_ACCESS_OPEN,
    RESOLUTION_HOUR,
    RESOLUTION_QUARTER_HOUR,
    SCOPE_PRICES,
    ApiKey,
    Location,
    OsmundAccessError,
    OsmundAuthError,
    OsmundClient,
    OsmundConnectionError,
    OsmundError,
    OsmundScopeError,
    OsmundUnavailableError,
    PriceDay,
)

from .const import DANISH_TIME_ZONE, DOMAIN, LOGGER, TOMORROW_FROM, UPDATE_INTERVAL

if TYPE_CHECKING:
    from . import OsmundConfigEntry


@dataclass(slots=True)
class OsmundData:
    """What the integration holds between updates."""

    locations: dict[str, Location] = field(default_factory=dict)
    # Per location, the price days it holds, today and tomorrow only.
    prices: dict[str, dict[date, PriceDay]] = field(default_factory=dict)


def danish_now() -> datetime:
    """Now, in Danish time."""
    return dt_util.now(dt_util.get_time_zone(DANISH_TIME_ZONE))


def has_access(location: Location) -> bool:
    """Whether the API answers for this location."""
    return location.api_access == API_ACCESS_OPEN


def price_resolution(location: Location) -> str:
    """Prices by the quarter hour where the meter measures quarter hours, else by the hour.

    A meter that measures hours is billed at the average of the hour's four
    quarter-hour prices, which is what the hourly resolution answers.
    """
    if location.meter_resolution == RESOLUTION_QUARTER_HOUR:
        return RESOLUTION_QUARTER_HOUR
    return RESOLUTION_HOUR


def update_error(err: OsmundError) -> Exception:
    """The Home Assistant error an API error stands for, with a translated message.

    The API's own message is not shown: it is not translated. It stays on the
    chained error, which Home Assistant logs with debug logging on.
    """
    if isinstance(err, OsmundAuthError):
        return ConfigEntryAuthFailed(translation_domain=DOMAIN, translation_key="invalid_auth")
    if isinstance(err, OsmundScopeError):
        return ConfigEntryAuthFailed(translation_domain=DOMAIN, translation_key="missing_scope")
    if isinstance(err, OsmundUnavailableError):
        # The calls are shared with the customer's other tools: wait as long as the API says.
        return UpdateFailed(
            translation_domain=DOMAIN, translation_key="unavailable", retry_after=err.retry_after
        )
    if isinstance(err, OsmundConnectionError):
        # Not UpdateFailedUnreachable, which logs at info: it is new in 2026.12.
        return UpdateFailed(translation_domain=DOMAIN, translation_key="cannot_connect")
    return UpdateFailed(translation_domain=DOMAIN, translation_key="api_error")


class OsmundCoordinator(DataUpdateCoordinator[OsmundData]):
    """One coordinator per entry: every location the key can read."""

    config_entry: OsmundConfigEntry

    def __init__(self, hass: HomeAssistant, config_entry: OsmundConfigEntry, client: OsmundClient) -> None:
        """Poll every UPDATE_INTERVAL; most updates cost one call."""
        super().__init__(
            hass,
            LOGGER,
            config_entry=config_entry,
            name=DOMAIN,
            update_interval=UPDATE_INTERVAL,
        )
        self.client = client
        self.key: ApiKey | None = None

    @override
    async def _async_setup(self) -> None:
        """Read the key once: without the prices scope there is nothing to show."""
        try:
            me = await self.client.me()
        except OsmundError as err:
            raise update_error(err) from err
        self.key = me.key
        if SCOPE_PRICES not in me.key.scopes:
            raise ConfigEntryAuthFailed(translation_domain=DOMAIN, translation_key="missing_scope")
        # An entry set up before the API sent the account gets it now, so a new
        # key can be checked against it.
        if me.account is not None and self.config_entry.unique_id is None:
            self.hass.config_entries.async_update_entry(self.config_entry, unique_id=me.account.id)

    @override
    async def _async_update_data(self) -> OsmundData:
        """Read the locations, then only the price days that are missing or not complete."""
        now = danish_now()
        today = now.date()
        tomorrow = today + timedelta(days=1)
        # Before the first update there is no data yet.
        held = self.data.prices if self.data is not None else {}

        try:
            locations = await self.client.locations()
            prices: dict[str, dict[date, PriceDay]] = {}
            for location in locations:
                if not has_access(location):
                    continue
                prices[location.id] = await self._price_days(
                    location, held.get(location.id, {}), today, tomorrow, now
                )
        except OsmundError as err:
            raise update_error(err) from err

        return OsmundData(locations={location.id: location for location in locations}, prices=prices)

    async def _price_days(
        self,
        location: Location,
        held: dict[date, PriceDay],
        today: date,
        tomorrow: date,
        now: datetime,
    ) -> dict[date, PriceDay]:
        """Today's and tomorrow's prices at one location, fetching only what is missing."""
        resolution = price_resolution(location)
        # Yesterday's tomorrow is today: it is kept, not fetched again.
        days = {day: held[day] for day in (today, tomorrow) if day in held}

        try:
            if _needs(days.get(today), resolution):
                days[today] = await self.client.prices(location.id, today, resolution)
            if now.time() >= TOMORROW_FROM and _needs(days.get(tomorrow), resolution):
                try:
                    days[tomorrow] = await self.client.prices(location.id, tomorrow, resolution)
                except OsmundUnavailableError, OsmundAuthError, OsmundScopeError:
                    raise
                except OsmundError as err:
                    # Tomorrow is a bonus; today's prices still stand.
                    LOGGER.debug("Tomorrow's prices are not there yet: %s", err)
        except OsmundAccessError:
            # The location lost its access between two calls: show nothing for it.
            return {}
        return days


def _needs(day: PriceDay | None, resolution: str) -> bool:
    """Whether a price day must be fetched (again)."""
    return day is None or not day.complete or not day.intervals or day.resolution != resolution
