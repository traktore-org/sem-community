"""Two faults strict typing found in the sensor reader (#1523)."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from custom_components.solar_energy_management.coordinator import sensor_reader as sr
from custom_components.solar_energy_management.ha_energy_reader import (
    EnergyDashboardConfig,
)


def _reader(states: dict[str, str]) -> sr.SensorReader:
    r = sr.SensorReader.__new__(sr.SensorReader)
    r.hass = MagicMock()
    r.hass.states.get = lambda e: SimpleNamespace(
        state=states[e], attributes={"unit_of_measurement": "W"}) if e in states else None
    return r


def test_no_registry_gives_the_three_answers_the_caller_unpacks():
    """It gave two: the search for a grid pair ended in a ValueError."""
    r = _reader({})
    with patch.object(sr.er, "async_get", side_effect=RuntimeError("no registry")):
        assert r._declared_split_grid_power(MagicMock()) == (None, None, False)


def test_ready_with_the_energy_settings_reads_the_grid_sensor():
    """It asked the settings for a field they do not have."""
    r = _reader({"sensor.grid": "120"})
    r._energy_dashboard_config = EnergyDashboardConfig(grid_import_power="sensor.grid")
    assert r.sensors_ready() is True
    r = _reader({"sensor.grid": "unavailable"})
    r._energy_dashboard_config = EnergyDashboardConfig(grid_import_power="sensor.grid")
    assert r.sensors_ready() is False
