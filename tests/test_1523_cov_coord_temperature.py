"""(#1523) The outdoor temperature and its forecast, on a real coordinator.

Proves: the temperature at a time is the reading now for the current
hour, the forecast row that covers it later, and None beyond the forecast
or when it cannot be judged; the reading comes from the user's pick even
when the device crawl or the weather lookup fails; a found thermometer
that is gone is looked for again; the forecast is read from the picked
weather entity, a running read is not started twice, and rows that cannot
be read are left out.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.util import dt as dt_util

from custom_components.solar_energy_management import hardware_detection
from custom_components.solar_energy_management.coordinator import (
    coordinator as cm,
)
from custom_components.solar_energy_management.coordinator.coordinator import (
    SEMCoordinator,
)

from .test_1523_cov_coord_cycle_faults import make_rig

PICK = cm.CONF_OUTDOOR_TEMPERATURE_ENTITY
CELSIUS = {"unit_of_measurement": "°C", "device_class": "temperature"}


def _raises(*args: Any, **kwargs: Any) -> Any:
    raise RuntimeError("boom")


@pytest.fixture
def coord() -> SEMCoordinator:
    return make_rig().coord


# ── the temperature at a time ────────────────────────────────────────


def test_the_current_hour_is_the_reading_now(coord, monkeypatch):
    monkeypatch.setattr(coord, "_outdoor_temperature_or_none", lambda: 3.5)
    coord._temp_forecast = [(dt_util.now() - timedelta(hours=1), 9.0, "hourly")]
    assert coord._temperature_at(dt_util.now() + timedelta(minutes=10)) == 3.5


def test_a_later_hour_is_the_forecast_row_that_covers_it(coord, monkeypatch):
    monkeypatch.setattr(coord, "_outdoor_temperature_or_none", lambda: 3.5)
    base = (dt_util.now() + timedelta(hours=3)).replace(
        minute=0, second=0, microsecond=0)
    coord._temp_forecast = [
        (base, 1.0, "hourly"),
        (base + timedelta(hours=1), -2.0, "hourly"),
        (base + timedelta(days=2), 6.0, "daily"),
    ]
    assert coord._temperature_at(base + timedelta(minutes=20)) == 1.0
    assert coord._temperature_at(base + timedelta(minutes=80)) == -2.0
    # a daily row covers its whole day
    assert coord._temperature_at(base + timedelta(days=2, hours=13)) == 6.0
    # beyond the forecast: not known
    assert coord._temperature_at(base + timedelta(days=5)) is None


def test_a_time_that_cannot_be_compared_has_no_temperature(coord):
    assert coord._temperature_at(datetime(2026, 12, 31, 12, 0, 0)) is None


# ── the reading now ──────────────────────────────────────────────────


def test_no_home_assistant_means_no_temperature():
    assert SEMCoordinator._outdoor_temperature_or_none(
        SimpleNamespace(hass=None)) is None


def test_the_picked_sensor_reads_even_when_the_crawl_fails(coord, monkeypatch):
    coord.config[PICK] = "sensor.outside"
    coord.hass.states.set("sensor.outside", ("4.5", CELSIUS))
    monkeypatch.setattr(hardware_detection, "find_outdoor_temperature_sensors",
                        _raises)

    assert coord._outdoor_temperature_or_none() == 4.5
    assert coord._outdoor_temp_found == []
    assert coord._outdoor_temp_status == {
        "source": "configured", "celsius": 4.5, "candidates": 0}


def test_the_picked_sensor_reads_even_when_the_weather_lookup_fails(
        coord, monkeypatch):
    coord.config[PICK] = "sensor.outside"
    coord.hass.states.set("sensor.outside", ("-1.0", CELSIUS))
    monkeypatch.setattr(coord.hass.states, "async_all", _raises)

    assert coord._outdoor_temperature_or_none() == -1.0


def test_a_found_thermometer_that_is_gone_is_looked_for_again(coord, monkeypatch):
    monkeypatch.setattr(
        hardware_detection, "find_outdoor_temperature_sensors",
        lambda hass: [{"entity_id": "sensor.gone"}])

    assert coord._outdoor_temperature_or_none() is None
    assert coord._outdoor_temp_found == []          # the next rescan may find one
    assert coord._outdoor_temp_status["source"] == "none"


def test_a_state_read_that_fails_gives_no_temperature(coord, monkeypatch):
    coord.config[PICK] = "sensor.outside"
    monkeypatch.setattr(coord.hass.states, "get", _raises)

    assert coord._outdoor_temperature_or_none() is None
    assert coord._outdoor_temp_status["source"] == "none"


# ── the forecast ─────────────────────────────────────────────────────


def test_the_forecast_is_read_from_the_picked_weather_entity(coord, monkeypatch):
    coord.config[PICK] = "weather.home"
    assert coord._forecast_weather_entity() == "weather.home"

    # HA's own forecast twin is never the source: the first real one is
    coord.config[PICK] = "weather.forecast_home"
    monkeypatch.setattr(hardware_detection, "weather_entities",
                        lambda hass: ["weather.met", "weather.other"])
    assert coord._forecast_weather_entity() == "weather.met"

    monkeypatch.setattr(hardware_detection, "weather_entities", _raises)
    assert coord._forecast_weather_entity() is None


def test_a_running_forecast_read_is_not_started_twice(coord, monkeypatch):
    monkeypatch.setattr(coord, "_refresh_temperature_forecast", lambda: "the read")
    running = MagicMock()
    running.done.return_value = False
    coord._temp_forecast_task = running
    coord._temp_forecast_at = -1e9
    coord.hass.async_create_task.reset_mock()

    coord._maybe_refresh_temperature_forecast()
    coord.hass.async_create_task.assert_not_called()

    running.done.return_value = True
    coord._maybe_refresh_temperature_forecast()
    coord.hass.async_create_task.assert_called_once_with("the read")


def test_a_forecast_read_that_cannot_start_leaves_no_task(coord, monkeypatch):
    monkeypatch.setattr(coord, "_refresh_temperature_forecast", lambda: "the read")
    coord._temp_forecast_task = None
    coord._temp_forecast_at = -1e9
    coord.hass.async_create_task.side_effect = RuntimeError("no loop")

    coord._maybe_refresh_temperature_forecast()

    assert coord._temp_forecast_task is None


async def test_forecast_rows_that_cannot_be_read_are_left_out(coord):
    coord.config[PICK] = "weather.home"
    coord.hass.states.set("weather.home", ("cloudy", {"temperature_unit": "°C"}))
    good = (dt_util.now() + timedelta(hours=2)).replace(microsecond=0)
    coord.hass.services.async_call = AsyncMock(return_value={"weather.home": {
        "forecast": [
            {"datetime": good.isoformat(), "temperature": "warm"},   # no number
            {"datetime": "sometime", "temperature": 5.0},            # no time
            {"datetime": good.isoformat(), "temperature": 7.0},
        ]}})

    await coord._refresh_temperature_forecast()

    assert coord._temp_forecast == [(good, 7.0, "hourly")]


async def test_a_forecast_with_no_usable_row_keeps_the_last_one(coord):
    coord.config[PICK] = "weather.home"
    coord.hass.states.set("weather.home", ("cloudy", {"temperature_unit": "°C"}))
    coord._temp_forecast = [("kept", 1.0, "hourly")]
    when = (dt_util.now() + timedelta(hours=2)).replace(microsecond=0)
    coord.hass.services.async_call = AsyncMock(return_value={"weather.home": {
        "forecast": [{"datetime": when.isoformat(), "temperature": float("nan")}]}})

    await coord._refresh_temperature_forecast()

    assert coord._temp_forecast == [("kept", 1.0, "hourly")]
