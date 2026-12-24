"""#1536 — a device whose Mode ignores the goals the user set says so.

A heat pump had comfort goals and a step-down, and its Mode was Off. SEM
ignored both and published an empty reason code. The device row now carries
a code the Devices screen turns into a sentence. The code is added to the
payload only: the load engine never sees it.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from custom_components.solar_energy_management.coordinator import reason_codes as RC
from custom_components.solar_energy_management.coordinator.surplus_controller import (
    SurplusController,
)
from custom_components.solar_energy_management.devices.base import (
    ClimateDevice,
    DeviceControlMode,
    SwitchDevice,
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
from custom_components.solar_energy_management.tests.test_1062_hot_water_fields import _Hass

ROOT = Path(__file__).resolve().parent.parent
OFF, PEAK, SURPLUS = (DeviceControlMode.OFF, DeviceControlMode.PEAK_ONLY,
                      DeviceControlMode.SURPLUS)
CODES = {OFF: RC.LOAD_MODE_OFF_GOALS, PEAK: RC.LOAD_PEAK_ONLY_GOALS}


def _switch(hass):
    return SwitchDevice(hass, "dev", "Pump", rated_power=1000.0, entity_id="switch.dev")


def _climate(hass):
    return ClimateDevice(hass, "dev", "AC", rated_power=1000.0,
                         entity_id="climate.dev", hvac_mode="heat")


def _heat_pump(hass):
    return HeatPumpController(hass, device_id="dev", relay1_entity_id="switch.dev",
                              relay2_entity_id="switch.dev2")


def _hot_water(hass):
    return HotWaterController(hass, device_id="dev", entity_id="switch.dev")


KINDS = [_switch, _climate, _heat_pump, _hot_water]


def _comfort(dev):
    dev.comfort_target, dev.comfort_limit = 21.0, 18.0


async def _row(make, mode, *setters):
    """One real cycle, then the row the cards read: (hass, engine intent, row)."""
    hass = _Hass()
    for eid in ("switch.dev", "switch.dev2", "climate.dev"):
        hass.set(eid, "off")
    dev = make(hass)
    dev.control_mode = mode
    for setter in setters:
        setter(dev)
    sc = SurplusController(hass)
    sc.register_device(dev)
    await sc.update(0.0, price_level="expensive", is_night=False)
    reg = UnifiedDeviceRegistry.__new__(UnifiedDeviceRegistry)
    reg._device_goals, reg._surplus_controller = {}, sc
    return hass, sc.load_intent("dev"), reg._goal_payload("dev")["intent"]


@pytest.mark.asyncio
@pytest.mark.parametrize("make", KINDS)
class TestEveryDeviceKind:
    @pytest.mark.parametrize("mode", [OFF, PEAK])
    async def test_comfort_goals_the_mode_ignores(self, make, mode):
        hass, engine, row = await _row(make, mode, _comfort)
        assert row == {"on": False, "source": None, "code": CODES[mode]}
        # the engine's own intent stays as it was, and nothing was sent
        assert engine == {"on": False, "source": None, "code": ""}
        assert not hass.calls("turn_on") and not hass.calls("turn_off")

    @pytest.mark.parametrize("mode", [OFF, PEAK])
    async def test_nothing_set_is_silent(self, make, mode):
        _hass, _engine, row = await _row(make, mode)
        assert row["code"] == ""

    async def test_surplus_is_silent(self, make):
        _hass, engine, row = await _row(make, SURPLUS, _comfort)
        assert row == engine
        assert row["code"] not in CODES.values()


@pytest.mark.asyncio
class TestTheOtherGoals:
    @pytest.mark.parametrize("mode", [OFF, PEAK])
    async def test_step_down_alone(self, mode):
        _hass, _engine, row = await _row(
            _heat_pump, mode, lambda d: setattr(d, "step_down_action", "block"))
        assert row["code"] == CODES[mode]

    @pytest.mark.parametrize("goal", [
        {"daily_min_runtime_sec": 3600}, {"daily_max_runtime_sec": 3600},
        {"stop_entity": "sensor.x", "stop_at": 50.0}])
    async def test_run_time_and_stop(self, goal):
        _hass, _engine, row = await _row(
            _switch, OFF, lambda d: [setattr(d, k, v) for k, v in goal.items()])
        assert row["code"] == RC.LOAD_MODE_OFF_GOALS

    async def test_half_a_band_is_no_goal(self):
        """Keep at without its limit does nothing in any Mode."""
        _hass, _engine, row = await _row(
            _switch, OFF, lambda d: setattr(d, "comfort_target", 21.0))
        assert row["code"] == ""

    async def test_a_schedule_that_uses_the_goals_is_silent(self):
        def schedule(dev):
            dev.schedule_entity, dev.schedule_mode = "schedule.x", "surplus"
        _hass, _engine, row = await _row(_switch, OFF, _comfort, schedule)
        assert row["code"] == ""


def test_no_other_module_reads_the_codes():
    """Display only: the codes are named where they are defined and where the
    registry adds them to the payload, nowhere else."""
    names = ("LOAD_MODE_OFF_GOALS", "LOAD_PEAK_ONLY_GOALS",
             *(f'"{c}"' for c in CODES.values()))
    found = {str(p.relative_to(ROOT)) for p in ROOT.rglob("*.py")
             if not {"tests", "node_modules"} & set(p.relative_to(ROOT).parts)
             and any(n in p.read_text(encoding="utf-8") for n in names)}
    assert found == {"coordinator/reason_codes.py", "features/device_registry.py"}
