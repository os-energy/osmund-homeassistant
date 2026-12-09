"""Osmund sensors: prices, this month's cost, standby, the latest reading, invoices and the key."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import EntityCategory, UnitOfEnergy, UnitOfPower
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from osmund import (
    SCOPE_CONSUMPTION,
    SCOPE_COSTS,
    Amount,
    Invoice,
    Location,
    PriceDay,
    PriceInterval,
    RatedMonth,
)

from . import OsmundConfigEntry
from .coordinator import OsmundCoordinator, danish_now
from .entity import OsmundEntity, account_device, location_device
from .statistics import COST_UNIT
from .usage import CPH, OsmundUsageCoordinator

# Everything comes from the coordinators; nothing here calls the API.
PARALLEL_UPDATES = 0

PRICE_UNIT = f"{COST_UNIT}/{UnitOfEnergy.KILO_WATT_HOUR}"


# --------------------------------------------------------------------------
# Prices: the price now, and today's lowest and highest, in kr/kWh with VAT.
# --------------------------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class OsmundPriceDescription(SensorEntityDescription):
    """A price sensor: which interval of today it shows."""

    pick: Callable[[PriceDay], PriceInterval | None]


def _now(today: PriceDay) -> PriceInterval | None:
    return today.at(danish_now())


def _lowest(today: PriceDay) -> PriceInterval | None:
    return min(today.intervals, key=lambda i: i.total_inc_vat, default=None)


def _highest(today: PriceDay) -> PriceInterval | None:
    return max(today.intervals, key=lambda i: i.total_inc_vat, default=None)


# No device class: Home Assistant has none for a price per kWh, and `monetary`
# allows only `total`. Like the core price integrations, a price is a
# measurement in a currency per kWh.
PRICES: tuple[OsmundPriceDescription, ...] = (
    OsmundPriceDescription(
        key="price_now",
        native_unit_of_measurement=PRICE_UNIT,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=2,
        pick=_now,
    ),
    OsmundPriceDescription(
        key="price_lowest_today",
        native_unit_of_measurement=PRICE_UNIT,
        suggested_display_precision=2,
        pick=_lowest,
    ),
    OsmundPriceDescription(
        key="price_highest_today",
        native_unit_of_measurement=PRICE_UNIT,
        suggested_display_precision=2,
        pick=_highest,
    ),
)


class OsmundPriceSensor(OsmundEntity[OsmundCoordinator], SensorEntity):
    """A price at one location, read from the price days the coordinator holds."""

    entity_description: OsmundPriceDescription
    # The day's prices are for charts, not for the database.
    _unrecorded_attributes = frozenset({"today", "tomorrow"})

    def __init__(
        self, coordinator: OsmundCoordinator, location: Location, description: OsmundPriceDescription
    ) -> None:
        """Key the sensor on the location and the description."""
        super().__init__(coordinator, location.id, description.key, location_device(location))
        self.location_id = location.id
        self.entity_description = description

    def _days(self) -> tuple[PriceDay | None, PriceDay | None]:
        """Today's and tomorrow's price days, as held."""
        days = self.coordinator.data.prices.get(self.location_id, {})
        today = danish_now().date()
        return days.get(today), days.get(today + timedelta(days=1))

    def _interval(self) -> PriceInterval | None:
        today, _ = self._days()
        return self.entity_description.pick(today) if today else None

    @property
    def available(self) -> bool:
        """Only with a price to show."""
        return super().available and self._interval() is not None

    @property
    def native_value(self) -> float | None:
        """The price with VAT, kr/kWh."""
        interval = self._interval()
        return interval.total_inc_vat if interval else None

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """When the price applies; on the price now, today's and tomorrow's prices as well."""
        interval = self._interval()
        if interval is None:
            return None
        attributes: dict[str, Any] = {
            "start": interval.start.isoformat(),
            "end": interval.end.isoformat(),
            "spot": interval.spot,
            "total_ex_vat": interval.total_ex_vat,
        }
        if self.entity_description.key == "price_now":
            today, tomorrow = self._days()
            attributes["today"] = _series(today)
            attributes["tomorrow"] = _series(tomorrow)
            attributes["tomorrow_valid"] = bool(tomorrow and tomorrow.intervals)
            attributes["resolution"] = today.resolution if today else None
        return attributes


def _series(day: PriceDay | None) -> list[dict[str, Any]]:
    """A day's prices for a chart: start, end and the price with VAT."""
    if day is None:
        return []
    return [
        {"start": i.start.isoformat(), "end": i.end.isoformat(), "price": i.total_inc_vat}
        for i in day.intervals
    ]


# --------------------------------------------------------------------------
# One value per location or per account, from either coordinator.
# --------------------------------------------------------------------------


def _no_attributes(_coordinator: Any, _owner_id: str) -> dict[str, Any] | None:
    return None


@dataclass(frozen=True, kw_only=True)
class OsmundValueDescription(SensorEntityDescription):
    """A sensor that reads one value, and optionally its attributes, from what is held.

    Each function gets the coordinator and the owner: a location id, or the entry id.
    """

    value: Callable[[Any, str], Any]
    attributes: Callable[[Any, str], dict[str, Any] | None] = _no_attributes
    reset_at: Callable[[Any, str], datetime | None] | None = None


class OsmundValueSensor[CoordinatorT: OsmundCoordinator | OsmundUsageCoordinator](
    OsmundEntity[CoordinatorT], SensorEntity
):
    """A sensor whose value comes from one function of the coordinator's data."""

    entity_description: OsmundValueDescription

    def __init__(
        self,
        coordinator: CoordinatorT,
        owner_id: str,
        description: OsmundValueDescription,
        device: Any,
    ) -> None:
        """`owner_id` is the location id, or the entry id for the account."""
        super().__init__(coordinator, owner_id, description.key, device)
        self.owner_id = owner_id
        self.entity_description = description

    @property
    def available(self) -> bool:
        """Only with a value to show."""
        return super().available and self.native_value is not None

    @property
    def native_value(self) -> Any:
        """The value, from what the coordinator holds."""
        if self.coordinator.data is None:
            return None
        return self.entity_description.value(self.coordinator, self.owner_id)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """The details that go with the value."""
        if self.coordinator.data is None:
            return None
        return self.entity_description.attributes(self.coordinator, self.owner_id)

    @property
    def last_reset(self) -> datetime | None:
        """When a sum that restarts (this month's cost) last started again."""
        if self.entity_description.reset_at is None or self.coordinator.data is None:
            return None
        return self.entity_description.reset_at(self.coordinator, self.owner_id)


def _this_month(usage: OsmundUsageCoordinator, location_id: str) -> RatedMonth | None:
    """The rated month held, if it is this Danish month: after midnight on the 1st, last month's is not."""
    rated = usage.data.month_cost.get(location_id)
    today = danish_now().date()
    return rated if rated is not None and rated.month == f"{today.year:04d}-{today.month:02d}" else None


def _month_start(usage: OsmundUsageCoordinator, location_id: str) -> datetime | None:
    rated = _this_month(usage, location_id)
    if rated is None:
        return None
    year, month = (int(part) for part in rated.month.split("-"))
    return datetime(year, month, 1, tzinfo=CPH)


def _inc_vat(amount: Amount | None) -> float | None:
    return amount.inc_vat if amount is not None else None


def _month_cost(usage: OsmundUsageCoordinator, location_id: str) -> float | None:
    rated = _this_month(usage, location_id)
    return _inc_vat(rated.total_with_subscriptions) if rated else None


def _month_cost_attributes(usage: OsmundUsageCoordinator, location_id: str) -> dict[str, Any] | None:
    rated = _this_month(usage, location_id)
    if rated is None:
        return None
    per_kwh = _inc_vat(rated.total)
    with_subscriptions = _inc_vat(rated.total_with_subscriptions)
    return {
        "month": rated.month,
        "kwh": rated.total_kwh,
        "per_kwh_inc_vat": per_kwh,
        "subscriptions_inc_vat": (
            round(with_subscriptions - per_kwh, 2)
            if with_subscriptions is not None and per_kwh is not None
            else None
        ),
        "days_rated": rated.days_with_data,
        "days_in_month": rated.days_in_month,
        "rated_through": rated.days[-1].day.isoformat() if rated.days else None,
        "complete": rated.complete,
    }


def _standby(usage: OsmundUsageCoordinator, location_id: str) -> float | None:
    month = usage.data.standby.get(location_id)
    return month.standby_kw if month else None


def _standby_attributes(usage: OsmundUsageCoordinator, location_id: str) -> dict[str, Any] | None:
    month = usage.data.standby.get(location_id)
    return {"month": month.month} if month else None


def _measured_through(prices: OsmundCoordinator, location_id: str) -> datetime | None:
    location = prices.data.locations.get(location_id)
    return location.consumption_through if location else None


def _latest(usage: OsmundUsageCoordinator) -> Invoice | None:
    return usage.data.invoices[0] if usage.data.invoices else None


def _latest_invoice(usage: OsmundUsageCoordinator, _entry_id: str) -> float | None:
    invoice = _latest(usage)
    return _inc_vat(invoice.total) if invoice else None


def _day(value: date | None) -> str | None:
    return value.isoformat() if value else None


def _latest_invoice_attributes(usage: OsmundUsageCoordinator, _entry_id: str) -> dict[str, Any] | None:
    invoice = _latest(usage)
    if invoice is None:
        return None
    return {
        "number": invoice.invoice_no,
        "type": invoice.type,
        "invoice_date": _day(invoice.invoice_date),
        "due_date": _day(invoice.due_date),
        "paid": invoice.paid,
        "outstanding": invoice.outstanding,
        "total_ex_vat": invoice.total.ex_vat if invoice.total is not None else None,
        "lines": [
            {
                "description": line.description,
                "quantity": line.quantity,
                "unit": line.unit,
                "inc_vat": line.inc_vat,
                "period_start": _day(line.period_start),
                "period_end": _day(line.period_end),
            }
            for line in invoice.lines
        ],
    }


def _unpaid(usage: OsmundUsageCoordinator) -> list[Invoice]:
    return [invoice for invoice in usage.data.invoices if (invoice.outstanding or 0) > 0]


def _outstanding(usage: OsmundUsageCoordinator, _entry_id: str) -> float | None:
    if not usage.invoices_known:
        return None
    return round(sum(invoice.outstanding or 0 for invoice in _unpaid(usage)), 2)


def _outstanding_attributes(usage: OsmundUsageCoordinator, _entry_id: str) -> dict[str, Any]:
    unpaid = _unpaid(usage)
    return {
        "invoices": [invoice.invoice_no for invoice in unpaid],
        "earliest_due_date": _day(min((i.due_date for i in unpaid if i.due_date), default=None)),
    }


def _key_expires(prices: OsmundCoordinator, _entry_id: str) -> datetime | None:
    return prices.key.expires_at if prices.key else None


MONTH_COST = OsmundValueDescription(
    key="cost_this_month",
    device_class=SensorDeviceClass.MONETARY,
    state_class=SensorStateClass.TOTAL,
    native_unit_of_measurement=COST_UNIT,
    suggested_display_precision=2,
    value=_month_cost,
    attributes=_month_cost_attributes,
    reset_at=_month_start,
)
STANDBY = OsmundValueDescription(
    key="standby",
    device_class=SensorDeviceClass.POWER,
    state_class=SensorStateClass.MEASUREMENT,
    native_unit_of_measurement=UnitOfPower.KILO_WATT,
    suggested_display_precision=3,
    value=_standby,
    attributes=_standby_attributes,
)
MEASURED_THROUGH = OsmundValueDescription(
    key="measured_through",
    device_class=SensorDeviceClass.TIMESTAMP,
    value=_measured_through,
)
LATEST_INVOICE = OsmundValueDescription(
    key="latest_invoice",
    device_class=SensorDeviceClass.MONETARY,
    native_unit_of_measurement=COST_UNIT,
    suggested_display_precision=2,
    value=_latest_invoice,
    attributes=_latest_invoice_attributes,
)
OUTSTANDING = OsmundValueDescription(
    key="outstanding",
    device_class=SensorDeviceClass.MONETARY,
    native_unit_of_measurement=COST_UNIT,
    suggested_display_precision=2,
    value=_outstanding,
    attributes=_outstanding_attributes,
)
KEY_EXPIRES = OsmundValueDescription(
    key="key_expires",
    device_class=SensorDeviceClass.TIMESTAMP,
    entity_category=EntityCategory.DIAGNOSTIC,
    value=_key_expires,
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: OsmundConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Prices and what the key's scopes allow per location; invoices and the key for the account."""
    prices = entry.runtime_data.prices
    usage = entry.runtime_data.usage
    consumption = usage.has_scope(SCOPE_CONSUMPTION)
    costs = usage.has_scope(SCOPE_COSTS)

    entities: list[SensorEntity] = []
    for location_id in prices.data.prices:
        location = prices.data.locations[location_id]
        device = location_device(location)
        entities.extend(OsmundPriceSensor(prices, location, description) for description in PRICES)
        if consumption:
            entities.append(OsmundValueSensor(prices, location_id, MEASURED_THROUGH, device))
            entities.append(OsmundValueSensor(usage, location_id, STANDBY, device))
        if costs:
            entities.append(OsmundValueSensor(usage, location_id, MONTH_COST, device))

    account = account_device(entry)
    entities.append(OsmundValueSensor(prices, entry.entry_id, KEY_EXPIRES, account))
    if costs:
        entities.append(OsmundValueSensor(usage, entry.entry_id, LATEST_INVOICE, account))
        entities.append(OsmundValueSensor(usage, entry.entry_id, OUTSTANDING, account))
    async_add_entities(entities)
