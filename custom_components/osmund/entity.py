"""The base of every Osmund entity: one device per location, and one for the account."""

from __future__ import annotations

from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity, DataUpdateCoordinator
from osmund import Location

from .const import DOCS_URL, DOMAIN


def location_device(location: Location) -> DeviceInfo:
    """A location, named after its name in the app when the key may read it."""
    return DeviceInfo(
        identifiers={(DOMAIN, location.id)},
        name=location.label or "Osmund",
        manufacturer="Osmund",
        model=f"Price area {location.price_area}" if location.price_area else None,
        entry_type=DeviceEntryType.SERVICE,
        configuration_url=DOCS_URL,
    )


def account_device(entry: ConfigEntry) -> DeviceInfo:
    """What belongs to the customer, not to one location: invoices and the key."""
    return DeviceInfo(
        identifiers={(DOMAIN, entry.entry_id)},
        name="Osmund",
        manufacturer="Osmund",
        model="Account",
        entry_type=DeviceEntryType.SERVICE,
        configuration_url=DOCS_URL,
    )


class OsmundEntity[CoordinatorT: DataUpdateCoordinator[Any]](CoordinatorEntity[CoordinatorT]):
    """An Osmund entity, keyed on the API's location id (or the entry), never on a name.

    It stays available on what it already holds when an update fails: the
    budget of calls is shared with the customer's other tools, so a 429 is
    normal, and a price read this morning is still the price.
    """

    _attr_has_entity_name = True

    def __init__(self, coordinator: CoordinatorT, owner_id: str, key: str, device: DeviceInfo) -> None:
        """`owner_id` is the location id, or the entry id for the account."""
        super().__init__(coordinator)
        self._attr_unique_id = f"{owner_id}_{key}"
        self._attr_translation_key = key
        self._attr_device_info = device

    @property
    def available(self) -> bool:
        """Whenever there is something held; the sensor decides whether it has a value."""
        return self.coordinator.data is not None
