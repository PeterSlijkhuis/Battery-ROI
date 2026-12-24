"""What Home Assistant's own statistics make of a reset."""

from datetime import timedelta

import pytest
from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.statistics import statistics_during_period
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_wait_recording_done,
    do_adhoc_statistics,
)

from .test_integration import _run, _setup


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(recorder_mock, enable_custom_integrations):
    """Replaces the fixture in conftest.py: the recorder must exist before anything else is set up."""


async def test_reset_is_not_booked_as_profit_or_loss(hass, freezer) -> None:
    await hass.config.async_set_time_zone("Europe/Amsterdam")
    start = dt_util.parse_datetime("2026-12-14T12:00:00+00:00")
    freezer.move_to(start)
    await async_setup_component(hass, "sensor", {})
    await _setup(hass, freezer)

    hass.states.async_set("sensor.home_battery_power", "-60000", {"unit_of_measurement": "W"})  # 7.20/h loss
    await _run(hass, freezer, timedelta(minutes=5))
    await async_wait_recording_done(hass)
    do_adhoc_statistics(hass, start=start)

    await hass.services.async_call(
        "button", "press", {"entity_id": "button.battery_roi_reset_totals"}, blocking=True
    )
    hass.states.async_set("sensor.home_battery_power", "0", {"unit_of_measurement": "W"})
    await _run(hass, freezer, timedelta(minutes=5))
    await async_wait_recording_done(hass)
    do_adhoc_statistics(hass, start=start + timedelta(minutes=5))
    await async_wait_recording_done(hass)

    ids = {f"sensor.battery_roi_profit_{key}" for key in ("total", "today", "this_month")}
    stats = await get_instance(hass).async_add_executor_job(
        statistics_during_period, hass, start, None, ids, "5minute", None, {"sum"}
    )
    sums = {entity_id: rows[-1]["sum"] for entity_id, rows in stats.items()}
    assert sums == {entity_id: pytest.approx(-0.6, abs=0.02) for entity_id in ids}
