"""#1536 — a heat pump in a warm room is stepped down in a shortfall too.

@RienduPre (NIBE VVM320, SG Ready on two relays, ``step_down=block``): with
the room above Keep at + offset the comfort band reads ``banked``, and the
heat pump reads that as its stop condition. Layer 1's clause 3 ("done for
the day") returned on it before clause 3f ever asked for the step-down, so
in an expensive hour with the house buying the pump was never blocked —
exactly when holding it back costs the least comfort. A block already sent
was released once the room warmed past the band. The peak step-down had the
same hole, and so did the daily cap.

The step-down is now one rule (``_step_down_intent``) and clause 3 asks it
before its two "done" stops for a load that is not running. The guard below
compares every done stop with the same load not done: the step-down answer
must not depend on it.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from custom_components.solar_energy_management.const import LoadManagementState
from custom_components.solar_energy_management.coordinator import reason_codes as RC
from custom_components.solar_energy_management.coordinator.surplus_controller import (
    SurplusController,
    _activate_owned,
    compute_load_intent,
)
from custom_components.solar_energy_management.devices.base import DeviceControlMode
from custom_components.solar_energy_management.devices.heat_pump_controller import (
    HeatPumpController,
    SGReadyState,
)
from custom_components.solar_energy_management.tests.test_1062_hot_water_fields import (
    _Hass,
)

from .test_1323_heat_pump_step_down import _served

ROOM = "sensor.room"
EXPENSIVE, NORMAL = "expensive", "normal"
NEAR = LoadManagementState.WARNING


def _pump(hass, *, room, action="block", climate=None):
    """The report's pump: Keep at 21 °C, offset 1, too cold at 20 °C."""
    hass.set("switch.sg1", "off")
    hass.set("switch.sg2", "off")
    hass.set(ROOM, room, unit_of_measurement="°C")
    hp = HeatPumpController(hass, relay1_entity_id="switch.sg1",
                            relay2_entity_id="switch.sg2",
                            climate_entity_id=climate,
                            rated_power=2000.0, min_power_threshold=2000.0,
                            step_down=action)
    hp._boot_adoption_pending = False
    hp.comfort_entity, hp.comfort_target = ROOM, 21.0
    hp.comfort_offset, hp.comfort_limit = 1.0, 20.0
    sc = SurplusController(hass)
    sc.register_device(hp)
    return sc, hp


async def _cycle(sc, n=1, *, price=NORMAL, buying=0.0, peak=None, overrides=None,
                 observer=False):
    for _ in range(n):
        await sc.update(0.0, price_level=price, peak_state=peak,
                        grid_import_w=buying, is_night=True,
                        load_overrides=overrides, observer=observer)


def _sg(hass):
    return (hass._states["switch.sg1"].state, hass._states["switch.sg2"].state)


def _intent(dev, **kw):
    kw.setdefault("remaining_surplus_w", 0.0)
    return compute_load_intent(dev, **kw)


# ── the report's table ────────────────────────────────────────────────────

@pytest.mark.asyncio
class TestTheReportsTable:
    @pytest.mark.parametrize("room,band", [
        ("20.5", "willing"), ("21.5", "willing"), ("22.3", "banked")])
    async def test_expensive_and_buying_blocks_at_every_room(self, room, band):
        hass = _Hass()
        sc, hp = _pump(hass, room=room)
        assert hp.comfort_state == band
        await _cycle(sc, price=EXPENSIVE, buying=1000.0)
        assert hp.is_stepped_down, band
        assert hp.sg_ready_state is SGReadyState.BLOCKED
        assert _sg(hass) == ("on", "off")
        assert sc.decision_log.records()[-1]["reason_code"] == RC.LOAD_STEP_DOWN_PRICE

    async def test_peak_near_blocks_a_warm_room(self):
        hass = _Hass()
        sc, hp = _pump(hass, room="22.3")
        await _cycle(sc, peak=NEAR)
        assert hp.is_stepped_down and _sg(hass) == ("on", "off")
        assert sc.decision_log.records()[-1]["reason_code"] == RC.LOAD_STEP_DOWN_PEAK

    async def test_the_setpoint_action_lowers_a_warm_room_and_puts_back(self):
        hass = _Hass()
        hass.set("climate.hp", "heat", temperature=21.0)
        sc, hp = _pump(hass, room="22.3", action="setpoint", climate="climate.hp")
        assert hp.comfort_state == "banked"
        await _cycle(sc, price=EXPENSIVE, buying=1000.0)
        assert hp.is_stepped_down and _sg(hass) == ("off", "off")
        sent = hass.calls("set_temperature", "climate.hp")
        assert [c.args[2]["temperature"] for c in sent] == [19.0]   # 21 − 2
        _served(hp)
        await _cycle(sc, price=NORMAL)
        sent = hass.calls("set_temperature", "climate.hp")
        assert [c.args[2]["temperature"] for c in sent] == [19.0, 21.0]
        assert not hp.is_stepped_down

    async def test_observer_says_it_and_sends_nothing(self):
        hass = _Hass()
        sc, hp = _pump(hass, room="22.3")
        await _cycle(sc, price=EXPENSIVE, buying=1000.0, observer=True)
        would = sc.observer_decisions[hp.device_id]
        assert (would["action"], would["reason_code"]) == (
            "step_down", RC.LOAD_STEP_DOWN_PRICE)
        hass.services.async_call.assert_not_awaited()
        assert not hp.is_stepped_down

    async def test_no_shortfall_still_says_its_stop(self):
        hass = _Hass()
        sc, hp = _pump(hass, room="22.3")
        await _cycle(sc, price=EXPENSIVE, buying=0.0)
        await _cycle(sc, price=NORMAL, buying=3000.0)
        assert not hp.is_stepped_down and _sg(hass) == ("off", "off")
        it = _intent(hp, price_is_expensive=False, buying_w=3000.0)
        assert (it.on, it.code, it.step_down) == (False, RC.LOAD_STOP_CONDITION, False)

    async def test_with_the_option_off_a_warm_room_is_unchanged(self):
        hass = _Hass()
        sc, hp = _pump(hass, room="22.3", action="off")
        await _cycle(sc, 3, price=EXPENSIVE, buying=3000.0, peak=NEAR)
        assert not hp.is_stepped_down
        hass.services.async_call.assert_not_awaited()
        it = _intent(hp, peak_freeze=True, price_is_expensive=True, buying_w=3000.0)
        assert it.code == RC.LOAD_STOP_CONDITION and not it.step_down


# ── a block already sent ──────────────────────────────────────────────────

@pytest.mark.asyncio
class TestABlockAlreadySent:
    async def test_the_room_warming_past_the_band_keeps_it(self):
        """Blocked while willing; the sun warms the room past Keep at + 1.
        The hold served and the hour still expensive with no sun left over,
        the block stays — before, the stop's plain off released it."""
        hass = _Hass()
        sc, hp = _pump(hass, room="21.5")
        await _cycle(sc, price=EXPENSIVE, buying=1000.0)
        assert hp.is_stepped_down
        hass.set(ROOM, "22.3", unit_of_measurement="°C")
        assert hp.comfort_state == "banked"
        _served(hp)
        await _cycle(sc, 5, price=EXPENSIVE, buying=0.0)   # its own effect
        assert hp.is_stepped_down and _sg(hass) == ("on", "off")
        assert len(hass.calls("turn_on", "switch.sg1")) == 1

    async def test_the_peak_gone_it_lets_go(self):
        hass = _Hass()
        sc, hp = _pump(hass, room="22.3")
        await _cycle(sc, peak=NEAR)
        assert hp.is_stepped_down
        await _cycle(sc, 3)
        assert hp.is_stepped_down, "inside its hold"
        _served(hp)
        await _cycle(sc)
        assert not hp.is_stepped_down and _sg(hass) == ("off", "off")

    async def test_the_price_gone_it_lets_go(self):
        hass = _Hass()
        sc, hp = _pump(hass, room="22.3")
        await _cycle(sc, price=EXPENSIVE, buying=1000.0)
        assert hp.is_stepped_down
        _served(hp)
        await _cycle(sc, price=NORMAL)
        assert not hp.is_stepped_down and _sg(hass) == ("off", "off")


# ── a one-off and a run ───────────────────────────────────────────────────

@pytest.mark.asyncio
class TestOneOffsAndARun:
    async def test_a_pause_keeps_only_the_peak_step_down(self):
        hass = _Hass()
        _sc, hp = _pump(hass, room="22.3")
        price = _intent(hp, price_is_expensive=True, buying_w=1000.0, override="skip")
        assert price.code == RC.LOAD_STOP_CONDITION and not price.step_down
        peak = _intent(hp, peak_freeze=True, override="skip")
        assert peak.code == RC.LOAD_STEP_DOWN_PEAK and peak.step_down

    async def test_run_now_is_never_held_back_for_the_price(self):
        hass = _Hass()
        _sc, hp = _pump(hass, room="22.3")
        price = _intent(hp, price_is_expensive=True, buying_w=1000.0, override="force")
        assert price.code == RC.LOAD_STOP_CONDITION and not price.step_down
        peak = _intent(hp, peak_freeze=True, override="force")
        assert peak.code == RC.LOAD_STEP_DOWN_PEAK and peak.step_down

    async def test_a_running_boost_ends_on_its_stop_not_a_step_down(self):
        hass = _Hass()
        _sc, hp = _pump(hass, room="20.5")
        assert await _activate_owned(hp, 2000.0) > 0
        hass.set(ROOM, "22.3", unit_of_measurement="°C")
        it = _intent(hp, peak_freeze=True, price_is_expensive=True, buying_w=3000.0)
        assert (it.on, it.code, it.step_down) == (False, RC.LOAD_STOP_CONDITION, False)

    async def test_the_daily_cap_does_not_hide_it(self):
        hass = _Hass()
        sc, hp = _pump(hass, room="21.5")
        hp.daily_max_runtime_sec = 3600
        hp._daily_runtime_accumulated_sec = 3600
        assert hp.daily_max_runtime_reached
        await _cycle(sc, price=EXPENSIVE, buying=1000.0)
        assert hp.is_stepped_down
        it = _intent(hp, price_is_expensive=False)
        assert it.code == RC.LOAD_DAILY_MAX and not it.step_down


# ── the guard: no "done" stop hides the step-down ─────────────────────────

def _stand_in(*, done, stepped):
    dev = SimpleNamespace(
        device_id="hp", name="HP", control_mode=DeviceControlMode.SURPLUS,
        is_active=False, is_enabled=True, rated_power=2000.0,
        min_power_threshold=2000.0, step_down_ready=True,
        is_stepped_down=stepped, daily_max_runtime_reached=False,
        stop_condition_met=False, get_current_consumption=lambda: 0.0)
    if done:
        setattr(dev, done, True)
    return dev


CAUSES = [
    dict(peak_freeze=True),
    dict(price_is_expensive=True, buying_w=1000.0),
    dict(price_is_expensive=True, buying_w=0.0),           # stepped: holds
    dict(price_is_expensive=True, buying_w=50.0, remaining_surplus_w=400.0),
    dict(price_is_expensive=False, buying_w=3000.0),
    dict(),
]


@pytest.mark.parametrize("done", ["daily_max_runtime_reached", "stop_condition_met"])
@pytest.mark.parametrize("cause", CAUSES)
@pytest.mark.parametrize("override", [None, "skip", "force"])
@pytest.mark.parametrize("stepped", [False, True])
def test_a_done_stop_never_changes_the_step_down(done, cause, override, stepped):
    """Class 20: the later branch must be reachable. A load that is done
    steps down exactly when the same load not done would; when it would
    not, the done stop says so, as before."""
    kw = dict(cause, override=override)
    free = _intent(_stand_in(done=None, stepped=stepped), **kw)
    capped = _intent(_stand_in(done=done, stepped=stepped), **kw)
    if free.step_down:
        assert (capped.on, capped.code, capped.step_down, capped.reason) == (
            free.on, free.code, free.step_down, free.reason)
    else:
        assert not capped.step_down and not capped.on
        assert capped.code == (RC.LOAD_DAILY_MAX if done == "daily_max_runtime_reached"
                               else RC.LOAD_STOP_CONDITION)


def test_the_guard_is_not_empty():
    """Both sides of the guard are taken: some inputs step down, some not."""
    seen = set()
    for cause in CAUSES:
        for override in (None, "skip", "force"):
            for stepped in (False, True):
                it = _intent(_stand_in(done="stop_condition_met", stepped=stepped),
                             **dict(cause, override=override))
                seen.add(it.code)
    assert {RC.LOAD_STEP_DOWN_PRICE, RC.LOAD_STEP_DOWN_PEAK,
            RC.LOAD_STOP_CONDITION} <= seen
