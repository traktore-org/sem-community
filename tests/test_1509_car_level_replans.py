"""(#1509) The car's level arrives — the night plan is made again.

Reported 23.12.2026 (2.4.0-beta.13, Tesla, "at least 60 %" by 06:00, 79 kWh
pack, Sun mode, cheap rate from 21:00): Home Assistant restarted at 09:50
with the car asleep, so its level read "unavailable" all day. With no level
the need is the whole pack (``_calculate_remaining_need``: no reading → full
capacity, #446/#1470), and the plan was made for 79 kWh. That does not fit
the cheap hours, so the plan did not cover the car and it started at 17:11
on the dear rate. The car woke and said 58 % at 17:12 — 1.6 kWh owed, which
the cheap hours deliver with ease — and the car charged on at the dear rate
until the reporter switched it Off at 17:24.

The plan is made again only when its ask signature moves, and for a car
with a % target that signature held none of what the need is made of: not
the % target, not the pack size, not whether the car's level is read. So
the plan made for the dark level stood all evening.

Now one term (``ev_night_targets.night_need_term``) holds the inputs of
``build_night_target_map`` that a delivery does not explain, read by the
same readers: the target type, the target, the pack size and whether the
need comes from a level at all. These tests drive the REAL tick, the REAL
signature and the REAL night need; only the plan builder is a spy.
"""
from __future__ import annotations

import ast
import inspect
import json
import textwrap
import time
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from custom_components.solar_energy_management.coordinator import (
    coordinator as coord_mod,
)
from custom_components.solar_energy_management.coordinator import (
    ev_night_targets,
)
from custom_components.solar_energy_management.coordinator.coordinator import (
    FORECAST_PLAN_WAIT_S,
    SEMCoordinator,
    demand_signature_changed,
)
from custom_components.solar_energy_management.coordinator.energy_plan_assembly import (
    EnergyPlanAssemblyMixin,
)
from custom_components.solar_energy_management.coordinator.ev_taper_detector import (
    EVTaperDetector,
)

from .ast_contracts import calls
from .test_1503_energy_plan_waits_for_forecast import _Reader, _Store


def _gets(fn) -> set:
    """Every string key ``fn`` reads with ``<x>.get("key", ...)``."""
    tree = ast.parse(textwrap.dedent(inspect.getsource(fn)))
    return {n.args[0].value for n in ast.walk(tree)
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
            and n.func.attr == "get" and n.args
            and isinstance(n.args[0], ast.Constant)
            and isinstance(n.args[0].value, str)}

#: 17:11, the night start on the reported evening; the night ends 06:00
EVENING = datetime(2026, 12, 23, 17, 11,
                   tzinfo=coord_mod.dt_util.DEFAULT_TIME_ZONE)
SOC = "sensor.car_battery"


class _States:
    def __init__(self):
        self.values = {}

    def get(self, eid):
        if eid not in self.values:
            return None
        return SimpleNamespace(state=self.values[eid], attributes={})


def _charger(**extra):
    cfg = {"id": "ev_charger", "charge_mode": "solar_plus_battery",
           "ev_target_type": "soc", "ev_target_soc": 60.0,
           "ev_battery_capacity_kwh": 79.0, "vehicle_soc_entity": SOC,
           "ev_target_time": "06:00", "daily_ev_target": 0.0}
    cfg.update(extra)
    return cfg


def _coord(cfg=None):
    """The reporter's shape after the restart: car plugged in, its level
    dark, no battery, the forecast read."""
    with patch.object(SEMCoordinator, "__init__", return_value=None):
        c = SEMCoordinator.__new__(SEMCoordinator)
    cfg = cfg or _charger()
    c.config = {"battery_capacity_kwh": 0, "ev_chargers": [cfg]}
    c.hass = SimpleNamespace(states=_States())
    c.hass.states.values[SOC] = "unavailable"
    c._ev_devices = {"ev_charger": object()}
    c._ev_taper_detectors = {"ev_charger": EVTaperDetector(
        {"ev_battery_capacity_kwh": 79.0})}
    c._charger_adapters = {}
    c._battery_charge_scheduler = None
    c.time_manager = SimpleNamespace(get_night_end_time=lambda: "06:00")
    reader = _Reader(installed=True)
    reader.load(EVENING, remaining=0.0, tomorrow=2.0)
    c._forecast_reader = reader
    c._forecast_tracker = None
    c._surplus_controller = None
    c._battery_adapters = None
    c._tariff_provider = SimpleNamespace(
        get_tariff_data=lambda: SimpleNamespace(upcoming_prices=[]))
    c._storage = _Store()
    c._boot_monotonic = time.monotonic() - FORECAST_PLAN_WAIT_S - 3600
    c._energy_plan_shadow = None
    c._shadow_plan_date = None
    c._plan_ev_conn_sig = None
    c._runtimes_restored = True
    c._manual_replan_requested = False
    c._replan_after_forecast = False
    #: one row per plan made: (cause, the car's night need it was made for)
    c.built = []

    def _build(scheduler, energy, power=None, replan_cause="initial"):
        need = ev_night_targets.build_night_target_map(c, energy)
        c.built.append((replan_cause, round(need["ev_charger"], 2)))
        c._energy_plan_shadow = {
            "computed_at": coord_mod.dt_util.now().isoformat(),
            "demands": [], "blocks": []}
        return True

    c._shadow_energy_plan = _build
    return c


def _power():
    return SimpleNamespace(ev_connected=True,
                           ev_connected_per_charger={"ev_charger": True},
                           ev_power_per_charger={"ev_charger": 0.0},
                           battery_soc_unavailable=False)


def _read(c, level):
    """One cycle of the car's level: the sensor, and the charger cycle's
    call that anchors the detector on a real reading
    (``_build_per_charger_intelligence`` → ``get_virtual_soc``)."""
    c.hass.states.values[SOC] = level
    try:
        value = float(level)
    except ValueError:
        return
    c._ev_taper_detectors["ev_charger"].get_virtual_soc(value)


def _tick(c):
    SEMCoordinator._energy_plan_tick(c, _power(), None)


def _need_term(c, cid="ev_charger"):
    terms = [t for t in c._energy_plan_demand_signature(_power())
             if isinstance(t, tuple) and t and t[0] == "ev_need" and t[1] == cid]
    assert len(terms) == 1, "the need term must be there, or a compare is vacuous"
    return terms[0]


@pytest.fixture
def evening(monkeypatch):
    monkeypatch.setattr(coord_mod.dt_util, "now", lambda *a, **k: EVENING)
    return EVENING


class TestTheReportedEvening:
    def test_the_level_arriving_makes_the_plan_again(self, evening):
        c = _coord()
        _tick(c)
        assert c.built == [("initial", 79.0)], "dark level: the whole pack"
        _read(c, "58")
        _tick(c)
        assert c.built == [("initial", 79.0), ("ask changed", 1.58)]

    def test_a_blink_after_the_reading_makes_no_new_plan(self, evening):
        """The detector keeps this plug-in's reading, so the need stays
        1.58 kWh while the sensor is dark: nothing to plan again (#939's
        cycling came from a gate that moved with each blink)."""
        c = _coord()
        _read(c, "58")
        _tick(c)
        assert c.built == [("initial", 1.58)]
        for level in ("unavailable", "58", "unknown", "58"):
            _read(c, level)
            _tick(c)
        assert c.built == [("initial", 1.58)]

    def test_a_car_charging_in_its_block_makes_no_new_plan(self, evening):
        """The level rising while the car charges is the plan working."""
        c = _coord()
        _read(c, "40")
        _tick(c)
        for level in ("41", "42.5", "45", "52"):
            _read(c, level)
            _tick(c)
        assert c.built == [("initial", 15.8)]

    def test_a_dark_level_all_night_makes_one_plan(self, evening):
        c = _coord()
        for _ in range(5):
            _tick(c)
        assert c.built == [("initial", 79.0)]


class TestWhatTheNeedIsMadeOf:
    """Each input that changes ``build_night_target_map`` for a car at rest
    moves the term; the readers are the night map's own."""

    @pytest.mark.parametrize("key,value", [
        ("ev_target_soc", 80.0),
        ("ev_battery_capacity_kwh", 60.0),
        ("ev_target_type", "kwh"),
    ])
    def test_a_setting_of_the_need_moves_the_term(self, key, value):
        # a mode that charges at night on any target, so the type switch
        # keeps the charger in the plan and the term in the signature
        c = _coord(_charger(charge_mode="min_plus_solar", daily_ev_target=10.0))
        _read(c, "58")
        before = _need_term(c)
        need_before = ev_night_targets.build_night_target_map(c, None)
        c.config["ev_chargers"][0][key] = value
        if key == "ev_battery_capacity_kwh":
            c._ev_taper_detectors["ev_charger"] = EVTaperDetector(
                {"ev_battery_capacity_kwh": value})
            _read(c, "58")
        assert ev_night_targets.build_night_target_map(c, None) != need_before
        assert _need_term(c) != before

    def test_the_level_being_read_moves_the_term(self):
        c = _coord()
        dark = _need_term(c)
        _read(c, "58")
        assert _need_term(c) != dark

    def test_a_kwh_target_from_the_main_settings_moves_the_term(self):
        """The night map gives a charger with no target of its own the
        main-settings one; a change there changes the need."""
        cfg = _charger(ev_target_type="kwh", charge_mode="min_plus_solar")
        cfg.pop("daily_ev_target")
        c = _coord(cfg)
        c.config["daily_ev_target"] = 8.0
        before = _need_term(c)
        c.config["daily_ev_target"] = 12.0
        assert _need_term(c) != before

    def test_a_car_known_away_has_no_term(self):
        """The plan leaves out a car a plug sensor says is away; its need
        is not read, so it cannot make a plan again (#638 round 4)."""
        c = _coord()
        power = _power()
        power.ev_connected_per_charger = {"ev_charger": False}
        power.ev_connected = False
        sig = c._energy_plan_demand_signature(power)
        assert not [t for t in sig if isinstance(t, tuple) and t
                    and t[0] == "ev_need"]

    def test_a_charger_in_off_has_no_term(self):
        c = _coord(_charger(charge_mode="off"))
        sig = c._energy_plan_demand_signature(_power())
        assert not [t for t in sig if isinstance(t, tuple) and t
                    and t[0] == "ev_need"]


class TestARestart:
    """The plan is saved with its signature and restored after a restart;
    the detector's reading of this plug-in is not, so a car asleep after
    the restart has no level until it wakes."""

    @staticmethod
    def _restarted(before):
        after = _coord()
        state = json.loads(json.dumps(before._storage.state, default=str))
        SEMCoordinator._restore_energy_plan(after, state)
        assert after._shadow_plan_date is not None, "the plan was restored"
        return after

    def test_a_car_asleep_after_a_restart_keeps_the_plan(self, evening):
        """Made again, the plan would pack the battery and the loads around
        a 79 kWh car until it wakes — all night, if it sleeps on."""
        before = _coord()
        _read(before, "58")
        _tick(before)
        assert before.built == [("initial", 1.58)]
        after = self._restarted(before)
        assert ev_night_targets.build_night_target_map(after, None) == {
            "ev_charger": 79.0}, "the car's own need is the whole pack"
        for _ in range(3):
            _tick(after)
        assert after.built == []
        _read(after, "58")
        _tick(after)
        assert after.built == []

    def test_a_plan_for_the_whole_pack_is_made_again_when_the_car_wakes(
            self, evening):
        before = _coord()
        _tick(before)
        assert before.built == [("initial", 79.0)]
        after = self._restarted(before)
        _tick(after)
        assert after.built == []
        _read(after, "58")
        _tick(after)
        assert after.built == [("ask changed", 1.58)]


class TestTheNeedsOwnTest:
    """The term's "level read" bit is the need's own whole-pack test (no
    reading and no measured ceiling), not "the sensor reads a number"."""

    def test_a_blink_after_a_taper_keeps_the_bit(self):
        c = _coord()
        _read(c, "58")
        read = _need_term(c)
        det = c._ev_taper_detectors["ev_charger"]
        det.set_anchor("taper", None)      # the car slowed at its own limit
        _read(c, "unavailable")
        assert SEMCoordinator._resolve_charger_soc(
            c, "ev_charger", c.config["ev_chargers"][0]) is None
        assert _need_term(c) == read
        assert ev_night_targets.build_night_target_map(c, None)[
            "ev_charger"] < 79.0, "the need is not the whole pack"

    def test_a_blink_after_a_refuted_anchor_keeps_the_bit(self):
        c = _coord()
        _read(c, "58")
        read = _need_term(c)
        c._ev_taper_detectors["ev_charger"]._soc_anchored = False   # #774
        _read(c, "unknown")
        assert _need_term(c) == read

    def test_the_bit_follows_the_whole_pack_case(self):
        c = _coord()
        assert _need_term(c)[-1] is False
        assert ev_night_targets.build_night_target_map(c, None) == {
            "ev_charger": 79.0}
        _read(c, "58")
        assert _need_term(c)[-1] is True


class TestTheCompare:
    SOC = ("ev_need", "ev_charger", "soc", 60.0, 79.0)

    def _sig(self, *need):
        return (("conn", (("ev_charger", True),)), need)

    def test_a_level_arriving_is_a_change(self):
        assert demand_signature_changed(self._sig(*self.SOC, False),
                                        self._sig(*self.SOC, True))

    def test_a_level_going_dark_is_not(self):
        assert not demand_signature_changed(self._sig(*self.SOC, True),
                                            self._sig(*self.SOC, False))

    def test_a_setting_change_with_the_level_going_dark_is(self):
        moved = ("ev_need", "ev_charger", "soc", 80.0, 79.0)
        assert demand_signature_changed(self._sig(*self.SOC, True),
                                        self._sig(*moved, False))

    def test_a_kwh_target_change_is(self):
        assert demand_signature_changed(
            self._sig("ev_need", "ev_charger", "kwh", 8.0),
            self._sig("ev_need", "ev_charger", "kwh", 12.0))

    def test_a_term_appearing_is(self):
        assert demand_signature_changed(
            (("conn", ()),), (("conn", ()), (*self.SOC, False)))

    def test_a_term_vanishing_is(self):
        assert demand_signature_changed(
            (("conn", ()), (*self.SOC, True)), (("conn", ()),))

    def test_a_switch_from_percent_to_kwh_is(self):
        assert demand_signature_changed(
            self._sig(*self.SOC, True),
            self._sig("ev_need", "ev_charger", "kwh", 0.0))

    def test_two_chargers_one_going_dark_is_not(self):
        other = ("ev_need", "box_2", "soc", 80.0, 60.0)
        assert not demand_signature_changed(
            (("conn", ()), (*self.SOC, True), (*other, True)),
            (("conn", ()), (*self.SOC, False), (*other, True)))

    def test_two_chargers_one_going_dark_one_moving_is(self):
        other = ("ev_need", "box_2", "soc", 80.0, 60.0)
        moved = ("ev_need", "box_2", "soc", 90.0, 60.0)
        assert demand_signature_changed(
            (("conn", ()), (*self.SOC, True), (*other, True)),
            (("conn", ()), (*self.SOC, False), (*moved, True)))


class TestTheSizesTheCarIsPackedWith:
    """(#1509 sweep) The other inputs the collector packs a car with."""

    @pytest.mark.parametrize("key,value", [
        ("ev_max_current", 10.0), ("ev_min_current", 8.0)])
    def test_a_current_setting_moves_the_signature(self, key, value):
        c = _coord()
        before = c._energy_plan_demand_signature(_power())
        c.config["ev_chargers"][0][key] = value
        assert c._energy_plan_demand_signature(_power()) != before

    def test_a_priority_drag_moves_the_signature(self):
        c = _coord()
        slot = {"ev_charger": 3}
        c._device_registry = SimpleNamespace(
            priority_for=lambda cid, seed: slot[cid])
        before = c._energy_plan_demand_signature(_power())
        slot["ev_charger"] = 1
        assert c._energy_plan_demand_signature(_power()) != before

    def test_the_collector_and_the_signature_read_one_helper(self):
        collector = EnergyPlanAssemblyMixin._shadow_energy_plan
        assert calls(collector, "plan_ev_size")
        assert not calls(collector, "_ev_priority_for")
        assert not _gets(collector) & {"ev_max_current", "ev_min_current"}
        assert calls(EnergyPlanAssemblyMixin._energy_plan_demand_signature,
                     "plan_ev_size")


class TestOneReader:
    def test_the_term_asks_the_night_maps_readers(self):
        term = ev_night_targets.night_need_term
        for reader in ("charger_target_type", "_resolve_charger_soc",
                       "_soc_need", "night_kwh_target"):
            assert calls(term, reader), reader
        assert calls(ev_night_targets.build_night_target_map, "night_kwh_target")

    def test_the_need_reads_the_same_settings_helper(self):
        need = SEMCoordinator._calculate_remaining_need
        assert calls(need, "_soc_need")
        assert not _gets(need) & {"ev_battery_capacity_kwh", "ev_target_soc"}

    def test_the_signature_holds_the_term(self):
        assert calls(EnergyPlanAssemblyMixin._energy_plan_demand_signature,
                     "night_need_term")
