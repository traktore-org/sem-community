"""#1409 — a load that holds much more than the power the user set gets a
notice. The number the user set does not move.
"""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from homeassistant.helpers import issue_registry as ir

from custom_components.solar_energy_management.const import DOMAIN
from custom_components.solar_energy_management.coordinator.repair_issues import (
    raise_set_power_exceeded,
)
from custom_components.solar_energy_management.devices.base import (
    DeviceState,
    SwitchDevice,
)
from custom_components.solar_energy_management.devices.heat_pump_controller import (
    HeatPumpController,
)


def _hass(watts: float) -> MagicMock:
    hass = MagicMock()
    hass.states.get = MagicMock(return_value=SimpleNamespace(
        state=str(watts), attributes={"unit_of_measurement": "W"}))
    return hass


def _pump(rated: float, watts: float) -> HeatPumpController:
    return HeatPumpController(
        hass=_hass(watts), device_id="hp", name="Heat pump",
        rated_power=rated, climate_entity_id="climate.hp",
        power_entity_id="sensor.hp_power")


def _hold(dev, seconds: float = 180.0, start: float = 1000.0) -> None:
    dev._status.state = DeviceState.ACTIVE
    t = start
    while t <= start + seconds:
        dev.calibrate_rated_power(now=t)
        t += 10.0


@pytest.mark.unit
class TestTheDeviceRemembers:
    def test_a_held_6_kw_on_a_2_kw_setting_is_remembered(self):
        pump = _pump(2000.0, 6000.0)
        _hold(pump)
        assert pump.held_above_set_power_w == 6000.0
        assert pump.rated_power == 2000.0          # the setting stands

    def test_one_reading_is_not_a_held_level(self):
        pump = _pump(2000.0, 6000.0)
        _hold(pump, seconds=60.0)
        assert pump.held_above_set_power_w is None

    @pytest.mark.parametrize("rated,watts", [
        (2000.0, 2900.0),    # under 1.5 times the setting
        (400.0, 650.0),      # 1.6 times, but under 300 W above it
        (2000.0, 1500.0),    # below the setting
    ])
    def test_a_small_overshoot_is_not_remembered(self, rated, watts):
        pump = _pump(rated, watts)
        _hold(pump)
        assert pump.held_above_set_power_w is None

    def test_a_load_with_no_set_power_learns_and_gets_no_notice(self):
        sw = SwitchDevice(
            hass=_hass(3000.0), device_id="d", name="Pool", rated_power=0,
            priority=5, entity_id="switch.pool",
            power_entity_id="sensor.pool_power")
        _hold(sw)
        assert sw.rated_power == 3000.0
        assert sw.held_above_set_power_w is None

    def test_an_idle_load_is_never_judged(self):
        pump = _pump(2000.0, 6000.0)
        for t in range(1000, 1300, 10):
            pump.calibrate_rated_power(now=float(t))
        assert pump.held_above_set_power_w is None


def _issue(hass, did="hp"):
    return ir.async_get(hass).async_get_issue(DOMAIN, f"set_power_exceeded_{did}")


class TestTheRepair:
    async def test_it_is_raised_with_both_numbers(self, hass):
        pump = _pump(2000.0, 6000.0)
        _hold(pump)
        raise_set_power_exceeded(hass, {"hp": pump})
        issue = _issue(hass)
        assert issue is not None
        assert issue.translation_key == "set_power_exceeded"
        assert issue.translation_placeholders == {
            "name": "Heat pump", "set_w": "2000", "held_w": "6000"}
        assert issue.severity == ir.IssueSeverity.WARNING
        assert issue.is_fixable is False

    async def test_no_overshoot_no_repair(self, hass):
        raise_set_power_exceeded(hass, {"hp": _pump(2000.0, 1800.0)})
        assert _issue(hass) is None

    async def test_a_raised_setting_clears_it(self, hass):
        pump = _pump(2000.0, 6000.0)
        _hold(pump)
        raise_set_power_exceeded(hass, {"hp": pump})
        assert _issue(hass) is not None
        # the setting is raised: the device is rebuilt and starts clean
        raise_set_power_exceeded(hass, {"hp": _pump(6000.0, 6000.0)})
        assert _issue(hass) is None

    async def test_a_removed_load_takes_its_repair_with_it(self, hass):
        pump = _pump(2000.0, 6000.0)
        _hold(pump)
        raise_set_power_exceeded(hass, {"hp": pump})
        raise_set_power_exceeded(hass, {})
        assert _issue(hass) is None

    async def test_other_repairs_are_left_alone(self, hass):
        ir.async_create_issue(
            hass, domain=DOMAIN, issue_id="heater_no_rise_hot_water",
            is_fixable=False, severity=ir.IssueSeverity.WARNING,
            translation_key="heater_no_rise")
        raise_set_power_exceeded(hass, {})
        assert ir.async_get(hass).async_get_issue(
            DOMAIN, "heater_no_rise_hot_water") is not None

    async def test_a_stand_in_device_does_not_raise(self, hass):
        raise_set_power_exceeded(hass, {"m": MagicMock()})
        assert _issue(hass, "m") is None
