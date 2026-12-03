"""(arch audit 3A) Every load decision sits in its deciding layer; the act
layers only execute or damp writes.

Before: ``reconcile_load`` (layer 3) decided which stops beat the minimum
run; layer 2 wrote the cycle's price onto each device for layer 1 to read;
``activate()`` refused a start in silence; the two restore paths switched a
load back on that the user had set to Off while it was shed; one re-tune
went out unlogged; watch-only said WOULD DEACTIVATE for a load the live seam
holds on its minimum run.
"""
from __future__ import annotations

import ast
import asyncio
import inspect
import logging
import textwrap
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.solar_energy_management.coordinator import reason_codes as RC
from custom_components.solar_energy_management.coordinator import surplus_controller as SC
from custom_components.solar_energy_management.coordinator.surplus_controller import (
    LoadIntent,
    _goal_hour_holds,
    compute_load_intent,
    reconcile_load,
    stamp_intent,
    stop_beats_min_run,
)
from custom_components.solar_energy_management.devices.base import (
    DeviceControlMode,
    DeviceState,
    SwitchDevice,
)


def _hass(**states):
    hass = MagicMock()
    hass.config.units.temperature_unit = "°C"

    def _get(eid):
        v = states.get(eid.replace(".", "__"))
        if v is None:
            return None
        st = MagicMock()
        st.state, st.attributes = str(v), {"unit_of_measurement": "°C"}
        return st
    hass.states.get.side_effect = _get
    return hass


def _switch(*, active=True, min_on=1800):
    dev = SwitchDevice(_hass(), "pump", "Pump", rated_power=800.0,
                       entity_id="switch.pump")
    dev.control_mode = DeviceControlMode.SURPLUS
    dev.min_on_seconds = min_on
    if active:
        dev._status.state = DeviceState.ACTIVE
        dev._last_activated = datetime.now() - timedelta(seconds=60)
    return dev


def _tank(temp=45.0, *, active=True):
    from custom_components.solar_energy_management.devices.hot_water_controller import (
        HotWaterController,
    )
    dev = HotWaterController(hass=_hass(sensor__tank=temp), entity_id="switch.boiler",
                             temperature_entity_id="sensor.tank",
                             solar_target_temp=55.0, rated_power=3000.0)
    dev.control_mode = DeviceControlMode.SURPLUS
    if active:
        dev._status.state = DeviceState.ACTIVE
    return dev


def _off(code):
    return LoadIntent(False, 0.0, None, "stop", code)


def _tree(fn):
    return ast.parse(textwrap.dedent(inspect.getsource(fn)))


def _called(fn) -> set:
    names = set()
    for n in ast.walk(_tree(fn)):
        if isinstance(n, ast.Call):
            f = n.func
            names.add(f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", ""))
    return names


@pytest.mark.unit
class TestTheMinRunRuleLivesInLayerOne:
    def test_mode_off_and_disabled_beat_it_for_any_load(self):
        dev = _switch()
        assert stop_beats_min_run(dev, _off(RC.LOAD_MODE_OFF))
        assert stop_beats_min_run(dev, _off(RC.LOAD_DISABLED))

    def test_a_heater_stop_beats_it_only_for_a_tank(self):
        assert stop_beats_min_run(_tank(), _off(RC.LOAD_AT_TARGET))
        assert stop_beats_min_run(_tank(), _off(RC.LOAD_STOP_CONDITION))
        assert stop_beats_min_run(_tank(), _off(RC.LOAD_LEGIONELLA_END))
        # a pump's compressor keeps its minimum run (round 10)
        assert not stop_beats_min_run(_switch(), _off(RC.LOAD_AT_TARGET))

    def test_an_ordinary_stop_or_a_start_never_does(self):
        assert not stop_beats_min_run(_tank(), _off(RC.LOAD_STOP))
        assert not stop_beats_min_run(
            _switch(), LoadIntent(True, 800.0, "solar", "sun"))

    def test_compute_load_intent_stamps_it(self):
        dev = _switch(active=True)
        dev.control_mode = DeviceControlMode.OFF
        it = compute_load_intent(dev, remaining_surplus_w=0.0)
        assert it.beats_min_run is stop_beats_min_run(dev, it)

    def test_layer_three_only_obeys_the_flag(self):
        called = _called(reconcile_load)
        for rule in ("_is_heater", "_heater_band", "stop_beats_min_run"):
            assert rule not in called, rule

    def test_layer_two_restamps_what_it_replaced(self):
        assert "stamp_intent" in _called(SC.SurplusController._desired_intents)

    def test_a_flagged_stop_goes_out_inside_the_minimum_run(self):
        dev = _switch()
        dev.deactivate = AsyncMock(side_effect=lambda: setattr(
            dev._status, "state", DeviceState.IDLE))
        it = stamp_intent(dev, _off(RC.LOAD_MODE_OFF))
        asyncio.run(reconcile_load(dev, it))
        dev.deactivate.assert_awaited_once()

    def test_an_unflagged_stop_waits_for_the_minimum_run(self):
        dev = _switch()
        dev.deactivate = AsyncMock()
        asyncio.run(reconcile_load(dev, stamp_intent(dev, _off(RC.LOAD_STOP))))
        dev.deactivate.assert_not_awaited()


@pytest.mark.unit
class TestThePriceIsAnInput:
    def test_no_code_writes_the_cycle_price_on_a_device(self):
        src = inspect.getsource(SC)
        for node in ast.walk(ast.parse(src)):
            if isinstance(node, (ast.Assign, ast.AugAssign)):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                for t in targets:
                    assert not (isinstance(t, ast.Attribute)
                                and t.attr in ("_cycle_price", "_cycle_price_tag")), t.attr

    def test_the_hour_rule_reads_its_inputs(self):
        dev = _switch()
        dev._comfort_goal_price = 0.30
        assert _goal_hour_holds(dev, False, "normal", 0.30)
        assert not _goal_hour_holds(dev, False, "normal", 0.35)
        assert not _goal_hour_holds(dev, False, "expensive", 0.20)
        assert _goal_hour_holds(dev, True, "expensive", 0.99)

    def test_a_keep_at_run_stores_the_price_from_the_intent(self):
        dev = _switch(active=False)
        it = LoadIntent(True, 800.0, "cheap_grid", "keep at", RC.LOAD_COMFORT_GOAL,
                        price_now=0.27)
        SC._apply_source_markers(dev, it)
        assert dev._comfort_goal_price == 0.27


@pytest.mark.unit
class TestWatchOnlySaysWhatLiveDoes:
    def _observe(self, dev, intent):
        ctl = MagicMock()
        SC._reconcile_load_observe(dev, intent, dev.is_active, controller=ctl)
        return ctl.record_observer_decision.call_args.args[1]

    def test_a_minimum_run_holds_the_would_line_too(self):
        dev = _switch()
        seen = self._observe(dev, stamp_intent(dev, _off(RC.LOAD_STOP)))
        assert seen.on and seen.code == RC.LOAD_MIN_RUN_HOLD

    def test_a_stop_that_beats_it_is_a_would_stop(self):
        dev = _switch()
        seen = self._observe(dev, stamp_intent(dev, _off(RC.LOAD_MODE_OFF)))
        assert not seen.on

    def test_a_start_inside_the_minimum_pause_is_not_a_would_start(self):
        dev = _switch(active=False)
        dev.min_off_seconds = 600
        dev._last_deactivated = datetime.now() - timedelta(seconds=30)
        seen = self._observe(dev, LoadIntent(True, 800.0, "solar", "sun"))
        assert not seen.on

    def test_the_activation_delay_does_not_hide_a_would_start(self):
        dev = _switch(active=False)
        dev.activation_delay_seconds = 120     # its clock runs live only
        seen = self._observe(dev, LoadIntent(True, 800.0, "solar", "sun"))
        assert seen.on


@pytest.mark.unit
class TestActivateNeverRefusesInSilence:
    def test_a_tank_on_vacation_says_so(self, caplog):
        dev = _tank(active=False)
        dev.vacation = True
        dev.vacation_dhw_surplus = False
        with caplog.at_level(logging.WARNING):
            assert asyncio.run(dev.activate(3000.0)) == 0.0
        assert dev._last_activation_path == "vacation_blocked"
        assert any("refused a start" in r.getMessage() for r in caplog.records)

    def test_a_tank_at_target_says_so(self, caplog):
        dev = _tank(temp=70.0, active=False)
        with caplog.at_level(logging.WARNING):
            assert asyncio.run(dev.activate(3000.0)) == 0.0
        assert dev._last_activation_path == "blocked_unsafe"
        assert any("refused a start" in r.getMessage() for r in caplog.records)


@pytest.mark.unit
class TestTheStaleTargetRetuneIsLogged:
    def test_it_goes_through_the_logged_seam(self):
        tree = _tree(reconcile_load)
        raw = [n for n in ast.walk(tree)
               if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
               and n.func.attr == "adjust_power"]
        assert raw == [], "a re-tune in layer 3 goes through _adjust_owned"


@pytest.mark.unit
class TestARestoreAsksTheOptIn:
    def _lm(self, info):
        from custom_components.solar_energy_management.features.load_management import (
            LoadManagementCoordinator,
        )
        from custom_components.solar_energy_management.features.shed_ledger import ShedLedger
        lm = LoadManagementCoordinator.__new__(LoadManagementCoordinator)
        lm.hass = MagicMock()
        lm.hass.services.async_call = AsyncMock()
        lm._observer_mode = False
        lm._devices = {"plug": info}
        lm._devices_shed = ["plug"]
        lm._ledger = ShedLedger(MagicMock(async_save=AsyncMock()))
        lm._shedding_now = set()
        lm._recover_noted = set()
        lm._send = AsyncMock(return_value=True)
        lm._can_restore_device = MagicMock(return_value=True)
        lm._peak_managed_elsewhere = MagicMock(return_value=False)
        return lm

    def test_a_load_set_to_off_while_shed_is_not_switched_on(self):
        info = {"control": {"type": "switch", "entity": "switch.plug"},
                "control_mode": "off", "friendly_name": "Plug",
                "_pre_shed_was_on": True}
        lm = self._lm(info)
        asyncio.run(lm._restore_device("plug"))
        lm._send.assert_not_awaited()
        assert "plug" not in lm._devices_shed

    def test_the_ledger_pass_drops_it_too(self):
        info = {"control": {"type": "switch", "entity": "switch.plug"},
                "control_mode": "off", "friendly_name": "Plug"}
        lm = self._lm(info)
        lm._ledger.records["plug"] = {"entity": "switch.plug", "kind": "switch",
                                      "prior": "on", "at": datetime.now().isoformat()}
        lm._ledger.async_drop = AsyncMock()
        out = asyncio.run(lm._recover_one("plug", needs_device=False))
        assert out == "dropped"
        lm._send.assert_not_awaited()


@pytest.mark.unit
class TestTheStartupBatteryRestoreChecksFirst:
    def test_watch_only_and_yield_come_before_any_write(self):
        from custom_components.solar_energy_management.coordinator.actuate_battery import (
            restore_discharge_limit_on_startup,
        )
        tree = _tree(restore_discharge_limit_on_startup)
        fn = tree.body[0]
        first_write = next(
            i for i, st in enumerate(fn.body)
            if any(isinstance(n, ast.Attribute) and n.attr == "async_call"
                   for n in ast.walk(st)))
        before = fn.body[:first_write]
        names = {n.id for st in before for n in ast.walk(st) if isinstance(n, ast.Name)}
        consts = {n.value for st in before for n in ast.walk(st)
                  if isinstance(n, ast.Constant) and isinstance(n.value, str)}
        assert "yielded" in names
        assert "observer_mode" in consts
