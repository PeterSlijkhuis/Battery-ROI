"""Battery ROI sensors."""

from __future__ import annotations

from collections.abc import Callable
from datetime import date, datetime, timedelta
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.const import PERCENTAGE, UnitOfEnergy, UnitOfTime
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.util import dt as dt_util

from . import BatteryRoiConfigEntry, BatteryRoiHub
from .const import CONF_BATTERY_COST, DOMAIN, VERSION


# Entities only read the hub's memory, so updates never need to wait for each other.
PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant, entry: BatteryRoiConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    hub = entry.runtime_data
    currency = hass.config.currency

    def money(key: str, value, attrs=None, last_reset=None):
        return RoiSensor(
            hub, entry, key, value, attrs,
            unit=currency, device_class=SensorDeviceClass.MONETARY, state_class=SensorStateClass.TOTAL,
            last_reset=last_reset,
        )

    def reset_at() -> datetime | None:
        # Only Reset starts a new cycle. A backfill that changes the totals is
        # booked as a plain change, so it is never counted twice.
        at = hub.acc.totals.reset_at
        return None if at is None else datetime.fromisoformat(at)

    def cycle(day: str | None) -> datetime | None:
        # Today and this month also start over at a reset, not only at midnight.
        return _latest(_start_of(day), reset_at())

    def month_start() -> str | None:
        month = hub.acc.totals.month_key
        return month and f"{month}-01"

    def counting_from() -> str | None:
        since = hub.acc.totals.since
        start = _latest(_start_of(month_start()), since and datetime.fromisoformat(since))
        return start and start.isoformat()

    entities = [
        RateSensor(
            hub, entry, "rate",
            lambda: _round(hub.acc.rate(), 4),
            # The card compares this with its own version to spot a stale browser copy.
            lambda: {**hub.live, "version": VERSION},
            unit=f"{currency}/h", state_class=SensorStateClass.MEASUREMENT, icon="mdi:cash-sync",
            precision=2,
        ),
        money(
            "profit_total",
            lambda: _round(hub.acc.totals.profit),
            lambda: {"tracking_since": hub.acc.totals.since},
            reset_at,
        ),
        money(
            "profit_today",
            lambda: _round(hub.acc.totals.today),
            lambda: {"last_period": _round(hub.acc.totals.yesterday)},
            # Without it, statistics book the midnight drop to 0 as a loss.
            lambda: cycle(hub.acc.totals.day),
        ),
        money(
            "profit_this_month",
            lambda: _round(hub.acc.totals.month),
            # The card's pace needs the days really counted, which last_reset does not
            # tell after a backfill or in the month of installation.
            lambda: {"last_period": _round(hub.acc.totals.last_month), "counting_from": counting_from()},
            lambda: cycle(month_start()),
        ),
        RoiSensor(
            hub, entry, "energy_charged",
            lambda: _round(hub.acc.totals.energy_in, 3), None,
            unit=UnitOfEnergy.KILO_WATT_HOUR, device_class=SensorDeviceClass.ENERGY,
            state_class=SensorStateClass.TOTAL, last_reset=reset_at,
        ),
        RoiSensor(
            hub, entry, "energy_discharged",
            lambda: _round(hub.acc.totals.energy_out, 3), None,
            unit=UnitOfEnergy.KILO_WATT_HOUR, device_class=SensorDeviceClass.ENERGY,
            state_class=SensorStateClass.TOTAL, last_reset=reset_at,
        ),
        RoiSensor(
            hub, entry, "efficiency",
            lambda: _round(hub.acc.efficiency(), 1), None,
            unit=PERCENTAGE, state_class=SensorStateClass.MEASUREMENT, icon="mdi:battery-sync",
        ),
    ]
    if hub.config.get(CONF_BATTERY_COST):
        cost = hub.config[CONF_BATTERY_COST]
        entities.append(
            RoiSensor(
                hub, entry, "payback",
                lambda: _round(hub.acc.payback_years(cost, dt_util.now()), 1),
                lambda: {
                    "battery_cost": cost,
                    "tracking_since": hub.acc.totals.since,
                    "paid_back_on": _paid_back_on(hub.acc.payback_years(cost, dt_util.now())),
                },
                unit=UnitOfTime.YEARS, icon="mdi:scale-balance",
            )
        )
    async_add_entities(entities)


def _paid_back_on(years: float | None) -> str | None:
    if years is None:
        return None
    return (dt_util.now() + timedelta(days=years * 365.25)).date().isoformat()


def _start_of(day: str | None) -> datetime | None:
    """Local midnight at the start of an ISO date."""
    return None if day is None else dt_util.start_of_local_day(date.fromisoformat(day))


def _latest(*moments: datetime | None) -> datetime | None:
    return max((m for m in moments if m), default=None)


def _round(value: float | None, digits: int = 2) -> float | None:
    return None if value is None else round(value, digits)


class RoiSensor(SensorEntity):
    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(
        self,
        hub: BatteryRoiHub,
        entry: BatteryRoiConfigEntry,
        key: str,
        value: Callable[[], Any],
        attrs: Callable[[], dict] | None,
        *,
        unit: str | None = None,
        device_class: SensorDeviceClass | None = None,
        state_class: SensorStateClass | None = None,
        icon: str | None = None,
        precision: int | None = None,
        last_reset: Callable[[], datetime | None] | None = None,
    ) -> None:
        self._hub = hub
        self._value = value
        self._attrs = attrs
        self._last_reset = last_reset
        self._attr_translation_key = key
        # English ids in every language, so dashboards and the card's defaults keep working.
        self.entity_id = f"sensor.{DOMAIN}_{key}"
        self._attr_unique_id = f"{entry.entry_id}_{key}"
        self._attr_native_unit_of_measurement = unit
        self._attr_device_class = device_class
        self._attr_state_class = state_class
        self._attr_icon = icon
        self._attr_suggested_display_precision = precision
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name="Battery ROI",
            sw_version=VERSION,
            entry_type=DeviceEntryType.SERVICE,
        )

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            async_dispatcher_connect(self.hass, self._hub.signal, self.async_write_ha_state)
        )

    @property
    def native_value(self):
        return self._value()

    @property
    def last_reset(self) -> datetime | None:
        return self._last_reset() if self._last_reset else None

    @property
    def extra_state_attributes(self) -> dict | None:
        return self._attrs() if self._attrs else None


class RateSensor(RoiSensor):
    # Live readings for the card; recording them would add a row per update.
    _unrecorded_attributes = frozenset({"price", "feed_in_price", "grid_kw", "solar_kw", "soc", "version"})
