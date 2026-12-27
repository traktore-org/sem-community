"""#1409 — SG-Ready 4 ("forced on") is sent only for a start on spare sun.

A start on bought power (cheap hours, the house battery, the comfort
floor) or the user's "run now" sends SG-Ready 3 and leaves the pump to
decide how hard it runs.
"""
from __future__ import annotations

import ast
from pathlib import Path

import pytest

from custom_components.solar_energy_management.coordinator.surplus_controller import (
    OVERRIDE_SOURCE,
    PAID_SOURCES,
    SurplusController,
    _activate_owned,
)
from custom_components.solar_energy_management.devices.heat_pump_controller import (
    HeatPumpController,
    SGReadyState,
)
from custom_components.solar_energy_management.tests.test_1062_hot_water_fields import (
    _Hass,
)

_ROOT = Path(__file__).resolve().parents[1]


def _pump(rated=6000.0):
    hass = _Hass()
    hass.set("switch.sg1", "off")
    hass.set("switch.sg2", "off")
    hp = HeatPumpController(hass, relay1_entity_id="switch.sg1",
                            relay2_entity_id="switch.sg2", rated_power=rated)
    hp._boot_adoption_pending = False
    sc = SurplusController(hass)
    sc.register_device(hp)
    return sc, hp


@pytest.mark.asyncio
class TestTheSignal:

    async def test_spare_sun_for_a_big_pump_sends_state_4(self):
        sc, hp = _pump()
        for _ in range(4):
            await sc.update(6500.0)
        assert hp.is_active
        assert hp._hp_status.sg_ready_state == SGReadyState.FORCE_ON

    @pytest.mark.parametrize(
        "source", [*PAID_SOURCES, "tier1_battery", OVERRIDE_SOURCE, None])
    async def test_any_other_start_sends_state_3(self, source):
        _sc, hp = _pump()
        assert await _activate_owned(hp, 6000.0, source=source) > 0
        assert hp._hp_status.sg_ready_state == SGReadyState.BOOST
        assert hp._last_activation_path.startswith("boost")

    async def test_the_choke_point_on_sun_sends_state_4(self):
        _sc, hp = _pump()
        assert await _activate_owned(hp, 6000.0, source="solar") > 0
        assert hp._hp_status.sg_ready_state == SGReadyState.FORCE_ON

    async def test_a_small_pump_gets_state_3_on_sun_as_before(self):
        sc, hp = _pump(rated=2000.0)
        for _ in range(4):
            await sc.update(2800.0)
        assert hp._hp_status.sg_ready_state == SGReadyState.BOOST

    async def test_a_direct_call_behaves_as_before(self):
        _sc, hp = _pump()
        assert await hp.activate(6000.0) > 0
        assert hp._hp_status.sg_ready_state == SGReadyState.FORCE_ON


def test_the_start_is_handed_its_source():
    """The one call that starts a load tells it where its power comes from."""
    tree = ast.parse((_ROOT / "coordinator" / "surplus_controller.py").read_text())
    calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call)
             and getattr(n.func, "id", None) == "_activate_owned"]
    assert calls
    for call in calls:
        kw = {k.arg: ast.unparse(k.value) for k in call.keywords}
        assert kw.get("source") == "intent.source"
