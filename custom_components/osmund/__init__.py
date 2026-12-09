"""Osmund for Home Assistant: prices, consumption, cost and invoices from the Osmund API."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_API_KEY, Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import async_track_time_change
from osmund import OsmundClient

from .const import USER_AGENT
from .coordinator import OsmundCoordinator
from .usage import OsmundUsageCoordinator

PLATFORMS: list[Platform] = [Platform.SENSOR]


@dataclass(slots=True)
class OsmundRuntime:
    """The two coordinators of an entry: prices and locations, and what changes a few times a day."""

    prices: OsmundCoordinator
    usage: OsmundUsageCoordinator


type OsmundConfigEntry = ConfigEntry[OsmundRuntime]


async def async_setup_entry(hass: HomeAssistant, entry: OsmundConfigEntry) -> bool:
    """Set up Osmund from a config entry."""
    client = OsmundClient(async_get_clientsession(hass), entry.data[CONF_API_KEY], user_agent=USER_AGENT)
    prices = OsmundCoordinator(hass, entry, client)
    await prices.async_config_entry_first_refresh()
    usage = OsmundUsageCoordinator(hass, entry, client, prices)
    entry.runtime_data = OsmundRuntime(prices=prices, usage=usage)
    # The usage coordinator imports the statistics for the Energy dashboard. A coordinator
    # only updates while something listens, so it keeps one listener of its own for when
    # every usage sensor is disabled.
    entry.async_on_unload(usage.async_add_listener(lambda: None))

    # The price now changes on the quarter hour without a new call: tell the
    # sensors, and read nothing.
    @callback
    def _tick(_now: datetime) -> None:
        prices.async_update_listeners()

    entry.async_on_unload(async_track_time_change(hass, _tick, minute=(0, 15, 30, 45), second=1))

    # A location that gains or loses access gets its sensors on a reload.
    shown = _with_access(prices)

    @callback
    def _locations_changed() -> None:
        if prices.last_update_success and _with_access(prices) != shown:
            hass.config_entries.async_schedule_reload(entry.entry_id)

    entry.async_on_unload(prices.async_add_listener(_locations_changed))

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    # Consumption, cost and invoices never hold up the prices: a failure here
    # leaves their sensors waiting for the next hour, not the entry unloaded.
    await usage.async_refresh()
    return True


async def async_unload_entry(hass: HomeAssistant, entry: OsmundConfigEntry) -> bool:
    """Unload a config entry."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


def _with_access(coordinator: OsmundCoordinator) -> frozenset[str]:
    """The locations the key can read now."""
    return frozenset(coordinator.data.prices) if coordinator.data is not None else frozenset()
