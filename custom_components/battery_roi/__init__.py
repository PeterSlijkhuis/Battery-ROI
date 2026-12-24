"""Battery ROI: what your home battery earned by charging cheap and discharging dear."""

from __future__ import annotations

import logging
import shutil
from datetime import datetime, time, timedelta
from pathlib import Path

from homeassistant.components import persistent_notification
from homeassistant.components.frontend import add_extra_js_url
from homeassistant.components.http import StaticPathConfig
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import Event, HomeAssistant, State, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import (
    async_track_state_change_event,
    async_track_time_interval,
)
from homeassistant.helpers.storage import Store
from homeassistant.helpers.typing import ConfigType
from homeassistant.util import dt as dt_util

from . import backfill
from .accumulator import MAX_GAP, Accumulator, Sample
from .const import (
    CARD_URL,
    CONF_CHARGE_POWER,
    CONF_DISCHARGE_POWER,
    CONF_FEED_IN_COST,
    CONF_FEED_IN_FIXED,
    CONF_FEED_IN_PRICE,
    CONF_GRID_EXPORT_POWER,
    CONF_GRID_POWER,
    CONF_INSTALL_DATE,
    CONF_NET_METERING_UNTIL,
    CONF_POSITIVE_MEANS,
    CONF_NIGHT_END,
    CONF_NIGHT_START,
    CONF_NIGHT_WEEKEND,
    CONF_PRICE,
    CONF_PRICE_FIXED,
    CONF_PRICE_NIGHT,
    CONF_PRICE_SURCHARGE,
    CONF_SOC,
    CONF_SOLAR_POWER,
    CONF_STANDBY_POWER,
    CONF_VAT,
    CONF_WEAR_COST,
    DOMAIN,
    POSITIVE_CHARGING,
    VERSION,
)

_LOGGER = logging.getLogger(__name__)

PLATFORMS = [Platform.BUTTON, Platform.SENSOR]
TICK = timedelta(seconds=30)

type BatteryRoiConfigEntry = ConfigEntry[BatteryRoiHub]
# Charge power first: backfill reads from its statistics when Home Assistant ran.
_PROFIT_KEYS = (
    CONF_CHARGE_POWER, CONF_DISCHARGE_POWER, CONF_PRICE, CONF_FEED_IN_PRICE,
    CONF_GRID_POWER, CONF_GRID_EXPORT_POWER,
)
# Samples keep postponing a delayed save, so also save on a fixed beat
# in case Home Assistant stops without a clean shutdown.
SAVE_EVERY = timedelta(minutes=5)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Serve the dashboard card and load it on every dashboard."""
    await hass.http.async_register_static_paths(
        [StaticPathConfig(CARD_URL, str(Path(__file__).parent / "frontend"), False)]
    )
    add_extra_js_url(hass, f"{CARD_URL}/battery-roi-card.js?v={VERSION}")
    try:
        await _async_remove_local_copy(hass)
    except Exception:  # noqa: BLE001 - leftovers are harmless, the card still loads
        _LOGGER.warning("Could not remove the old card copy from /local", exc_info=True)
    return True


async def _async_remove_local_copy(hass: HomeAssistant) -> None:
    """Undo 0.5.1, which copied the card to /config/www and added it as a /local resource."""
    done: Store[dict] = Store(hass, 1, f"{DOMAIN}.local_copy_removed")
    if await done.async_load():
        return
    legacy = f"/local/{DOMAIN}/"
    lovelace = hass.data.get("lovelace")
    resources = lovelace.get("resources") if isinstance(lovelace, dict) else getattr(lovelace, "resources", None)
    if hasattr(resources, "async_delete_item"):
        await resources.async_get_info()  # loads the stored resources
        for item in list(resources.async_items()):
            if item["url"].startswith(legacy):
                await resources.async_delete_item(item["id"])
    await hass.async_add_executor_job(shutil.rmtree, hass.config.path("www", DOMAIN), True)
    await done.async_save({"version": VERSION})


async def async_setup_entry(hass: HomeAssistant, entry: BatteryRoiConfigEntry) -> bool:
    hub = BatteryRoiHub(hass, entry)
    await hub.async_start()
    entry.runtime_data = hub
    entry.async_on_unload(entry.add_update_listener(_async_reload))
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: BatteryRoiConfigEntry) -> bool:
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        await entry.runtime_data.async_stop()
    return unloaded


async def _async_reload(hass: HomeAssistant, entry: BatteryRoiConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)


def _kw(state: State | None) -> float | None:
    """Power in kW, whatever unit the source reports."""
    value = _float(state)
    if value is None:
        return None
    unit = (state.attributes.get("unit_of_measurement") or "W").strip()
    return value * {"W": 0.001, "kW": 1.0, "MW": 1000.0}.get(unit, 0.001)


def _per_kwh(state: State | None) -> float | None:
    """Price per kWh in main currency units (handles subunits like ct, öre, p and per MWh)."""
    value = _float(state)
    if value is None:
        return None
    unit = (state.attributes.get("unit_of_measurement") or "").lower().replace(" ", "")
    if "mwh" in unit:
        value /= 1000
    if unit.split("/")[0] in _SUBUNITS:
        value /= 100
    return value


# Hundredths of a currency: cents, Scandinavian öre/øre, British pence.
_SUBUNITS = {"ct", "c", "cent", "cents", "€ct", "c€", "öre", "øre", "ore", "p", "pence"}


def _float(state: State | None) -> float | None:
    try:
        return float(state.state)
    except (AttributeError, TypeError, ValueError):
        return None


class BatteryRoiHub:
    """Reads the chosen sensors, keeps the books, and tells the sensors to refresh."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        # Options replace the original answers wholesale, so cleared fields stay cleared.
        self.config = dict(entry.options or entry.data)
        self.signal = f"{DOMAIN}_{entry.entry_id}"
        self.store: Store[dict] = Store(hass, 1, f"{DOMAIN}.{entry.entry_id}")
        self.acc = Accumulator()
        self.live: dict[str, float | None] = {}
        self._unsubs: list = []
        self._issue_id = f"source_missing_{entry.entry_id}"
        self._unreadable_since: datetime | None = None

    async def async_start(self) -> None:
        self.acc = Accumulator(await self.store.async_load())
        self._unsubs = [
            async_track_state_change_event(self.hass, self._watched, self._on_change),
            async_track_time_interval(self.hass, self._on_tick, TICK),
            async_track_time_interval(self.hass, self._on_save, SAVE_EVERY),
        ]
        self._sample()
        install = self.config.get(CONF_INSTALL_DATE)
        if install and self.acc.totals.backfilled_from != install and "recorder" in self.hass.config.components:
            # Tied to the entry so an unload (options change) cancels it.
            self.entry.async_create_background_task(self.hass, self._async_backfill(install), f"{DOMAIN} backfill")

    def _entities(self, *keys: str) -> list[str]:
        return [self.config[k] for k in keys if self.config.get(k)]

    @property
    def _watched(self) -> list[str]:
        return self._entities(*_PROFIT_KEYS, CONF_SOLAR_POWER, CONF_SOC)

    async def _async_backfill(self, install: str) -> None:
        """Replace the totals with a replay of the recorded history since the install date."""
        start = dt_util.as_utc(datetime.combine(datetime.fromisoformat(install).date(), time(), dt_util.get_default_time_zone()))
        end = dt_util.utcnow()
        before = self.acc
        try:
            # Only what the profit depends on; solar and SoC are for the card.
            points, running = await backfill.async_load(self.hass, self._entities(*_PROFIT_KEYS), start, end)
            acc, first = await self.hass.async_add_executor_job(
                backfill.replay, points, start, end, lambda get, at: self._build(get, at)[0], running
            )
        except Exception:  # noqa: BLE001 - history is a bonus; live tracking must keep running
            _LOGGER.exception("Could not read history for Battery ROI")
            return
        if self.acc is not before:
            # Reset while the history was read: the user wants to start from now.
            return
        acc.totals.since = start.isoformat()
        acc.totals.backfilled_from = install
        # Same statistics cycle as before, or the replayed totals would be booked as a new one.
        acc.totals.reset_at = before.totals.reset_at
        self.acc = acc
        self._sample()
        await self.store.async_save(self.acc.as_dict())
        persistent_notification.async_create(
            self.hass,
            _backfill_message(self.hass, first, start),
            "Battery ROI",
            f"{DOMAIN}_backfill",
        )

    async def async_stop(self) -> None:
        for unsub in self._unsubs:
            unsub()
        ir.async_delete_issue(self.hass, DOMAIN, self._issue_id)
        await self.store.async_save(self.acc.as_dict())

    @callback
    def _on_change(self, event: Event) -> None:
        # Book every change, but only refresh the entities on the tick: a grid
        # meter updating every second would otherwise fill the recorder.
        self._sample(notify=False)

    @callback
    def _on_tick(self, now) -> None:
        self._sample()
        self._check_sources()

    def _unreadable(self) -> list[str]:
        """Sensors the profit depends on that give no number now."""
        keys = [k for k in _PROFIT_KEYS if k != CONF_PRICE or self._fixed_price(dt_util.now()) is None]
        return [e for e in self._entities(*keys) if _float(self.hass.states.get(e)) is None]

    @callback
    def _check_sources(self) -> None:
        """Raise a repair when a sensor stays away longer than the gap the books can bridge."""
        missing = self._unreadable()
        now = dt_util.utcnow()
        if not missing:
            self._unreadable_since = None
            ir.async_delete_issue(self.hass, DOMAIN, self._issue_id)
            return
        self._unreadable_since = self._unreadable_since or now
        if now - self._unreadable_since > MAX_GAP:
            ir.async_create_issue(
                self.hass, DOMAIN, self._issue_id,
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key="source_missing",
                translation_placeholders={"sensors": "\n".join(f"- `{e}`" for e in missing)},
            )

    async def async_reset(self) -> None:
        """Forget all totals; tracking starts again now."""
        # Mark the install date as handled, or the next restart would replay the history again.
        previous = {**self.acc.as_dict(), "previous": None}
        self.acc = Accumulator({
            "backfilled_from": self.config.get(CONF_INSTALL_DATE),
            "reset_at": dt_util.now().isoformat(),
            "previous": previous,
        })
        self._sample()
        await self.store.async_save(self.acc.as_dict())

    async def async_undo_reset(self) -> None:
        """Bring back the totals from before the last reset. What was booked since then is dropped."""
        previous = self.acc.totals.previous
        if previous is None:
            return
        self.acc = Accumulator({**previous, "reset_at": dt_util.now().isoformat()})
        self._sample()
        await self.store.async_save(self.acc.as_dict())

    async def _on_save(self, now) -> None:
        await self.store.async_save(self.acc.as_dict())

    @callback
    def _sample(self, notify: bool = True) -> None:
        sample, self.live = self._build(self.hass.states.get, dt_util.now())
        self.acc.update(dt_util.now(), sample)
        self.store.async_delay_save(self.acc.as_dict, 60)
        if notify:
            async_dispatcher_send(self.hass, self.signal)

    def _build(self, get, at: datetime) -> tuple[Sample | None, dict[str, float | None]]:
        """Turn the chosen sensors' states (live or from history) into a sample."""

        def read(key: str, parse):
            entity_id = self.config.get(key)
            return parse(get(entity_id)) if entity_id else None

        price = read(CONF_PRICE, _per_kwh)
        if price is not None:
            price += self.config.get(CONF_PRICE_SURCHARGE) or 0
            price *= 1 + (self.config.get(CONF_VAT) or 0) / 100
        else:
            # No price sensor, or it is unavailable: use the fixed tariff.
            price = self._fixed_price(dt_util.as_local(at))
        feed_in = read(CONF_FEED_IN_PRICE, _per_kwh)
        if feed_in is None:
            feed_in = self.config.get(CONF_FEED_IN_FIXED)
        # Under net metering an exported kWh is worth the full import price.
        until = self.config.get(CONF_NET_METERING_UNTIL)
        if until and dt_util.as_local(at).date().isoformat() < until:
            feed_in = None
        # Feed-in costs make an exported kWh worth less, also under net metering.
        cost = self.config.get(CONF_FEED_IN_COST)
        if cost and price is not None:
            feed_in = (price if feed_in is None else feed_in) - cost
        grid = read(CONF_GRID_POWER, _kw)
        if self.config.get(CONF_GRID_EXPORT_POWER):
            # Separate import and export sensors, both positive.
            export = read(CONF_GRID_EXPORT_POWER, _kw)
            grid = None if grid is None or export is None else grid - export

        charge = read(CONF_CHARGE_POWER, _kw)
        if self.config.get(CONF_DISCHARGE_POWER):
            discharge = read(CONF_DISCHARGE_POWER, _kw)
            charge = abs(charge) if charge is not None else None
            discharge = abs(discharge) if discharge is not None else None
        elif charge is not None:
            # One signed sensor: split it into its two directions.
            signed = charge if self.config.get(CONF_POSITIVE_MEANS, POSITIVE_CHARGING) == POSITIVE_CHARGING else -charge
            charge, discharge = max(signed, 0.0), max(-signed, 0.0)
        else:
            discharge = None

        # Shown on the card via the rate sensor's attributes.
        live = {
            "price": price,
            "feed_in_price": feed_in,
            "grid_kw": grid,
            "solar_kw": read(CONF_SOLAR_POWER, _kw),
            "soc": read(CONF_SOC, _float),
        }
        live = {k: None if v is None else round(v, 4) for k, v in live.items()}

        sample = None
        if None not in (charge, discharge, price):
            # A feed-in price only helps when the grid meter says which way power flows.
            split = feed_in is not None and grid is not None
            sample = Sample(
                charge, discharge, price,
                feed_in if split else None, grid if split else None,
                standby_kw=(self.config.get(CONF_STANDBY_POWER) or 0) / 1000,
                wear_per_kwh=self.config.get(CONF_WEAR_COST) or 0,
            )
        return sample, live

    def _fixed_price(self, at: datetime) -> float | None:
        """The fixed tariff, or the night tariff inside its hours (all-in prices)."""
        night = self.config.get(CONF_PRICE_NIGHT)
        if night is not None:
            if self.config.get(CONF_NIGHT_WEEKEND) and at.weekday() >= 5:
                return night
            now = at.time()
            start = time.fromisoformat(self.config.get(CONF_NIGHT_START, "23:00:00"))
            end = time.fromisoformat(self.config.get(CONF_NIGHT_END, "07:00:00"))
            if (start <= now < end) if start < end else (now >= start or now < end):
                return night
        return self.config.get(CONF_PRICE_FIXED)


def _backfill_message(hass: HomeAssistant, first: datetime | None, start: datetime) -> str:
    nl = hass.config.language.startswith("nl")
    if first is None:
        return (
            "Battery ROI vond geen bruikbare geschiedenis voor de gekozen sensoren. De totalen beginnen vanaf nu."
            if nl
            else "Battery ROI found no usable history for the chosen sensors. Totals start from now."
        )
    day = dt_util.as_local(first).date().isoformat()
    if first - start > timedelta(days=1):
        return (
            f"Battery ROI heeft de totalen ingevuld vanaf {day}. Oudere geschiedenis was niet beschikbaar."
            if nl
            else f"Battery ROI filled in the totals from {day}. Older history was not available."
        )
    return (
        f"Battery ROI heeft de totalen ingevuld vanaf {day}."
        if nl
        else f"Battery ROI filled in the totals from {day}."
    )
