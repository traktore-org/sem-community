"""#1409 — a rating the user typed stands; SEM learns only where none was given.

The report: a heat pump was set from 6000 W to 2000 W and its card still
said "rated 6.0 kW", so SEM waited for 6 kW of spare sun. The old setting
had been saved as if it were a measurement, and that save only goes up.
"""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.solar_energy_management.devices.base import (
    DeviceState,
    SwitchDevice,
    surplus_device_from_spec,
)
from custom_components.solar_energy_management.devices.heat_pump_controller import (
    HeatPumpController,
)
from custom_components.solar_energy_management.devices.hot_water_controller import (
    HotWaterController,
)
from custom_components.solar_energy_management.features.device_registry import (
    UnifiedDeviceRegistry,
)

RATED_POWER_HOLD_S = 120.0


def _hass(watts: float) -> MagicMock:
    hass = MagicMock()
    hass.states.get = MagicMock(return_value=SimpleNamespace(
        state=str(watts), attributes={"unit_of_measurement": "W"}))
    return hass


def _pump(rated: float, watts: float = 6000.0) -> HeatPumpController:
    return HeatPumpController(
        hass=_hass(watts), device_id="hp", name="Heat pump",
        rated_power=rated, climate_entity_id="climate.hp",
        power_entity_id="sensor.hp_power",
    )


def _hold(dev, seconds: float = RATED_POWER_HOLD_S + 60) -> None:
    """Show the device its sensor level for longer than the hold time."""
    dev._status.state = DeviceState.ACTIVE
    t = 1000.0
    while t <= 1000.0 + seconds:
        dev.calibrate_rated_power(now=t)
        t += 10.0


def _reg(devices) -> UnifiedDeviceRegistry:
    reg = UnifiedDeviceRegistry(MagicMock(), MagicMock(), MagicMock(), MagicMock())
    reg._rated_power_overrides = {}
    reg._rating_seed_attempted = set()
    reg._surplus_controller = MagicMock()
    reg._surplus_controller._devices = devices
    reg.hass = MagicMock()
    reg.hass.states.get = MagicMock(return_value=None)
    reg._save_storage = AsyncMock()
    reg._history_seeds_enabled = True
    return reg


@pytest.mark.unit
class TestTheFlag:
    def test_a_heat_pump_rating_is_the_users(self):
        assert _pump(2000.0).rated_power_given is True

    def test_a_hot_water_rating_is_the_users(self):
        hw = HotWaterController(
            hass=_hass(0), device_id="hot_water", name="Hot water",
            rated_power=2500.0, entity_id="switch.boiler")
        assert hw.rated_power_given is True

    def test_a_discovered_switch_has_no_given_rating(self):
        sw = SwitchDevice(
            hass=_hass(0), device_id="d", name="Pool", rated_power=0,
            priority=5, entity_id="switch.pool",
            power_entity_id="sensor.pool_power")
        assert sw.rated_power_given is False

    @pytest.mark.parametrize("dtype", ["switch", "climate"])
    def test_a_registration_with_a_rating_is_given(self, dtype):
        dev = surplus_device_from_spec(_hass(0), "x", {
            "device_type": dtype, "entity_id": f"{dtype}.x",
            "rated_power": 900, "power_entity_id": "sensor.x_power"})
        assert dev.rated_power_given is True

    def test_a_registration_without_a_rating_still_learns(self):
        dev = surplus_device_from_spec(_hass(0), "x", {
            "entity_id": "switch.x", "power_entity_id": "sensor.x_power"})
        assert dev.rated_power_given is False


@pytest.mark.unit
class TestLiveLearning:
    def test_a_held_6_kw_does_not_raise_a_2_kw_heat_pump(self):
        pump = _pump(2000.0, watts=6000.0)
        _hold(pump)
        assert pump.rated_power == 2000.0

    def test_a_switch_with_no_rating_still_learns(self):
        sw = SwitchDevice(
            hass=_hass(1400.0), device_id="d", name="Pool", rated_power=0,
            priority=5, entity_id="switch.pool",
            power_entity_id="sensor.pool_power")
        _hold(sw)
        assert sw.rated_power == 1400.0


@pytest.mark.unit
class TestTheStore:
    def test_a_given_rating_is_not_saved(self):
        reg = _reg({"hp": _pump(6000.0)})
        assert reg._capture_calibrated_ratings() is False
        assert "hp" not in reg._rated_power_overrides

    async def test_the_report_lowering_the_setting_works(self):
        """Saved 6000 from the old setting; the pump is rebuilt at 2000."""
        pump = _pump(2000.0)
        reg = _reg({"hp": pump})
        reg._rated_power_overrides["hp"] = 6000.0
        reg._history_held_power = AsyncMock(return_value=6000.0)
        assert await reg._seed_and_apply_ratings() is True   # the store changed
        assert pump.rated_power == 2000.0
        assert "hp" not in reg._rated_power_overrides
        reg._history_held_power.assert_not_awaited()

    async def test_history_does_not_raise_a_given_rating(self):
        pump = _pump(2000.0)
        reg = _reg({"hp": pump})
        reg._history_held_power = AsyncMock(return_value=6000.0)
        assert await reg._seed_and_apply_ratings() is False
        assert pump.rated_power == 2000.0

    async def test_a_learned_switch_keeps_its_saved_rating(self):
        sw = SimpleNamespace(
            rated_power=1000.0, power_entity_id="sensor.p", is_ev=False,
            min_power_threshold=1000.0, rated_power_measured=False)
        reg = _reg({"d": sw})
        reg._rated_power_overrides["d"] = 1140.0
        await reg._seed_and_apply_ratings()
        assert sw.rated_power == 1140.0
        assert reg._rated_power_overrides["d"] == 1140.0


@pytest.mark.unit
class TestNoRatingSet:
    """A default nobody set is not the user's number: such a load learns."""

    def test_a_heat_pump_with_no_setting_still_learns(self):
        pump = HeatPumpController(
            hass=_hass(3000.0), device_id="hp", name="Heat pump",
            rated_power=2000.0, climate_entity_id="climate.hp",
            power_entity_id="sensor.hp_power", rated_power_given=False)
        _hold(pump)
        assert pump.rated_power == 3000.0

    @pytest.mark.parametrize("bad", [0, -5, None])
    def test_a_bad_heat_pump_rating_is_not_given(self, bad):
        assert _pump(bad).rated_power_given is False

    def test_a_hot_water_rating_of_zero_is_not_given(self):
        hw = HotWaterController(
            hass=_hass(0), device_id="hot_water", name="Hot water",
            rated_power=0, entity_id="switch.boiler")
        assert hw.rated_power_given is False

    def test_setup_says_whether_the_setting_exists(self):
        import ast
        import pathlib
        src = pathlib.Path(__file__).parents[1].joinpath("__init__.py").read_text()
        seen = {}
        for node in ast.walk(ast.parse(src)):
            if isinstance(node, ast.Call) and getattr(node.func, "id", "") in (
                    "HeatPumpController", "HotWaterController"):
                kw = {k.arg: ast.unparse(k.value) for k in node.keywords}
                seen[node.func.id] = kw.get("rated_power_given")
        assert seen == {
            "HeatPumpController": "'heat_pump_rated_power' in _row",
            "HotWaterController": "'hot_water_rated_power' in full_config",
        }
