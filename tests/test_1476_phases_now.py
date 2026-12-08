"""#1476 — three checks used the configured phases, not the real ones.

A charger that changes phases runs on what SEM set or measured
(``ev_phases.running_phases``); ``decide()`` already prices on that count
(#1412, class 194). These still multiplied amps by the configured count
(3), so on a charger set to one phase they expected three times the power:

1. the EV power check in the trace: a correct one-phase charge read as
   stalled;
2. the canonical budget (``available_power`` / ``calculated_current``):
   the Min floor and the Now cap, and amps always read on 3 × 230 V;
3. the floor of the curtailment probe and the closed-meter grant
   (4140 W, not 1380 W);
4. the credit one charger takes from the next (sun, peak, night): the
   "left open" line of class 194.

The cycle tests run the real cycle (``CycleRig``) with a go-e-like select
that reads "1" (set to one phase, #1475).
"""
from __future__ import annotations

import ast
import inspect
import textwrap
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from custom_components.solar_energy_management.coordinator import (
    charger_cycle,
    curtailment,
)
from custom_components.solar_energy_management.coordinator.coordinator import (
    SEMCoordinator,
)
from custom_components.solar_energy_management.coordinator.ev_phases import (
    running_phases,
)

from .ast_contracts import reads_attribute
from .test_1403_full_power_state import _charger, _day_rig

SWITCHING = {"ev_phase_switching_enabled": True, "ev_phases": 3,
             "ev_voltage": 230, "ev_min_current": 6, "ev_max_current": 16}


# ── the one reader ────────────────────────────────────────────────────

class TestTheOneReader:

    def _coord(self, cfg, believed=1, capable=True, flat=None):
        return SimpleNamespace(
            config={**(flat or {}), "ev_chargers": [{"id": "wb", **cfg}]},
            _phase_believed={"wb": believed} if believed else {},
            _phase_capable={"wb": capable})

    def test_a_switching_charger_runs_on_its_belief(self):
        assert running_phases(self._coord(SWITCHING), "wb") == 1

    def test_no_belief_is_the_configured_count(self):
        assert running_phases(self._coord(SWITCHING, believed=None), "wb") == 3

    def test_a_switch_that_is_not_there_is_the_configured_count(self):
        assert running_phases(self._coord(SWITCHING, capable=False), "wb") == 3

    def test_a_charger_that_cannot_switch_keeps_its_count(self):
        cfg = {**SWITCHING, "ev_phase_switching_enabled": False}
        assert running_phases(self._coord(cfg), "wb") == 3
        cfg["ev_phases"] = 1
        assert running_phases(self._coord(cfg, believed=3), "wb") == 1

    def test_an_older_install_reads_the_flat_key(self):
        c = SimpleNamespace(config={"ev_phases": 1})
        assert running_phases(c, "ev_charger") == 1
        assert running_phases(SimpleNamespace(config={}), "ev_charger") == 3


# ── 1. the EV power check ─────────────────────────────────────────────

class _Trace:
    def __init__(self):
        self.subs = {}

    def subsystem(self, name):
        self.subs.setdefault(name, SimpleNamespace(
            management=None, process=None, integration=None))
        return self.subs[name]


def _trace_coord(believed=1, switching=True):
    c = object.__new__(SEMCoordinator)
    c._ev_devices = {"wb": SimpleNamespace(
        _current_setpoint=6, phases=3, voltage=230)}
    c._observer_mode = False
    c.config = {"ev_phases": 3, "ev_voltage": 230, "ev_chargers": [
        {"id": "wb", **SWITCHING,
         "ev_phase_switching_enabled": switching}]}
    c._phase_believed = {"wb": believed}
    c._phase_capable = {"wb": True}
    c.time_manager = MagicMock()
    c.time_manager.is_night_mode.return_value = False
    c._curtailment_last = None
    return c


def _match(coord, watts, per_charger=True):
    power = SimpleNamespace(battery_soc=60.0, ev_connected=True,
                            ev_power=watts)
    if per_charger:
        power.ev_power_per_charger = {"wb": watts}
    sem = SimpleNamespace(calculated_current=6, available_power=1380.0,
                          charging_strategy_reason="solar")
    t = _Trace()
    coord._trace_ev(t, sem, power)
    return t.subs["ev"].integration.data["match"]


class TestThePowerCheck:
    """6 A on one phase is 1380 W; a car takes a little less (1200 W).
    Three phases' 30 % is 1242 W, so the check called it stalled."""

    @pytest.mark.parametrize("per_charger", [True, False])
    def test_a_one_phase_charge_is_not_stalled(self, per_charger):
        assert _match(_trace_coord(), 1200.0, per_charger) is True

    @pytest.mark.parametrize("per_charger", [True, False])
    def test_a_stalled_one_phase_charge_still_reads_stalled(self, per_charger):
        assert _match(_trace_coord(), 0.0, per_charger) is False

    def test_a_charger_that_cannot_switch_keeps_its_count(self):
        """A belief on a charger without switching is no count (#1412)."""
        assert _match(_trace_coord(switching=False), 1200.0) is False


# ── 2. the canonical budget ───────────────────────────────────────────

PSM = "select.zap_psm"


def _set_to_one_phase(mode="always_max", **over):
    c = _charger(mode=mode, ev_phase_switching_enabled=True,
                 ev_phase_switch_entity=PSM, ev_phase_switch_value_1p="1",
                 ev_phase_switch_value_3p="2", phase_mode="1")
    c.update(over)
    return c


@pytest.mark.asyncio
class TestTheBudget:

    async def test_now_caps_at_one_phase(self):
        """Always max on a charger set to one phase: 16 A × 230 V, not
        three phases (11040 W) or the flat 32 A."""
        rig = _day_rig([_set_to_one_phase()], ev=3600)
        rig.hass.states.set(PSM, ("1", {"options": ["0", "1", "2"]}))
        for _ in range(3):
            res = await rig.tick()
        assert rig.coord._phase_believed.get("zap") == 1
        assert res["available_power"] == 16 * 230
        assert res["calculated_current"] == 16

    async def test_one_phase_amps_are_read_on_one_phase(self):
        """A one-phase charger (no switching): the budget's amps were read
        on 3 × 230 V — 3680 W showed as 5 A."""
        rig = _day_rig([_charger(mode="always_max", ev_phases=1)], ev=3600)
        for _ in range(2):
            res = await rig.tick()
        assert res["available_power"] == 16 * 230
        assert res["calculated_current"] == 16

    async def test_three_phases_cap_at_the_chargers_own_max(self):
        """The flat 32 A is not this 16 A charger's cap (#255 mirror)."""
        rig = _day_rig([_charger(mode="always_max")])
        for _ in range(2):
            res = await rig.tick()
        assert res["available_power"] == 16 * 3 * 230
        assert res["calculated_current"] == 16


# ── 3. the curtailment and closed-meter floor ─────────────────────────

class TestTheFloor:

    def test_the_floor_follows_the_phases_now(self):
        cfg = {"id": "wb", "charge_mode": "solar_only", **SWITCHING}
        config = {"ev_chargers": [cfg]}
        assert curtailment.solar_mode_floor(None, config) == (True, 4140.0)
        assert curtailment.solar_mode_floor(
            None, config, phases_for=lambda cid, c: 1) == (True, 1380.0)

    def test_the_grant_fills_the_gap_to_one_phase(self):
        """2500 W of sun already starts a 1380 W charge: nothing to buy.
        On three phases the grant bought 1640 W from the grid."""

        class _Prov:
            _last_price_source = "entity"

            def get_current_export_rate(self):
                return -0.20

            def get_current_import_rate(self):
                return 0.25

        class _Host:
            _absorb_grant_w = SEMCoordinator._absorb_grant_w

            def __init__(self):
                self.hass = None
                self.config = {"ev_absorb_grid_fill": True, "ev_chargers": [
                    {"id": "wb", "charge_mode": "solar_only", **SWITCHING}]}
                self._tariff_provider = _Prov()
                self._sink_verdicts = {
                    "grid_export": SimpleNamespace(state="closed")}
                self._phase_believed = {"wb": 1}
                self._phase_capable = {"wb": True}

            def _active_export_threshold(self):
                return 0.0

        h = _Host()
        power = SimpleNamespace(ev_connected=True, solar_power=3000.0,
                                home_consumption_power=500.0,
                                battery_charge_power=0.0)
        assert h._absorb_grant_w(power) == 0.0
        assert h._absorb_last["floor_w"] == 1380
        h._phase_believed = {"wb": 3}
        assert h._absorb_grant_w(power) == 4140.0 - 2500.0

    def test_both_coordinator_calls_pass_the_phases(self):
        tree = ast.parse(textwrap.dedent(inspect.getsource(SEMCoordinator)))
        calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call)
                 and getattr(n.func, "id", "") == "solar_mode_floor"]
        assert len(calls) == 2
        assert all("phases_for" in {k.arg for k in c.keywords} for c in calls)


# ── 4. the credit a charger takes from the next ───────────────────────

@pytest.mark.asyncio
class TestTheCredit:

    async def test_a_one_phase_charger_takes_one_phase_of_sun(self):
        a = _set_to_one_phase("solar_only", id="a", name="a",
                              ev_phase_switch_entity="select.a_psm",
                              ev_current_control_entity="number.a_current",
                              ev_connected_sensor="binary_sensor.a_connected",
                              ev_power_sensor="sensor.a_ev")
        b = _charger("b", mode="solar_only", ev_power_sensor="sensor.b_ev")
        rig = _day_rig([a, b], solar=14000, grid=9000, soc=95, ev=0)
        rig.coord.config["ev_enable_delay_seconds"] = 0
        rig.hass.states.set("select.a_psm", ("1", {"options": ["0", "1", "2"]}))
        rig.hass.states.set("sensor.a_ev", 0)
        rig.hass.states.set("sensor.b_ev", 0)
        for _ in range(4):
            res = await rig.tick()
        assert rig.coord._phase_believed.get("a") == 1
        amps_a = float(res["charger_a_commanded_current"])
        amps_b = float(res["charger_b_commanded_current"])
        assert amps_a >= 6 and amps_b >= 6
        want = amps_a * 1 * 230 + amps_b * 3 * 230
        assert rig.coord._solar_committed_w_per_cycle == pytest.approx(want)
        assert rig.coord._peak_committed_w_per_cycle == pytest.approx(want)

    async def test_a_belief_that_rises_this_cycle_is_not_under_credited(self):
        """(review) Always max, set to one phase; the app sets three. The
        view was priced on one phase, the tick reads three in the same
        cycle, and the charger draws 11 kW: its credit is three phases', so
        the charger after it is not handed 7.4 kW that is not there."""
        a = _set_to_one_phase("always_max", id="a", name="a",
                              phase_mode="auto",
                              ev_phase_switch_entity="select.a_psm",
                              ev_current_control_entity="number.a_current",
                              ev_connected_sensor="binary_sensor.a_connected",
                              ev_power_sensor="sensor.a_ev")
        b = _charger("b", mode="solar_only", ev_power_sensor="sensor.b_ev")
        rig = _day_rig([a, b], solar=14000, grid=9000, soc=95, ev=0)
        rig.coord.config["ev_enable_delay_seconds"] = 0
        rig.hass.states.set("select.a_psm", ("1", {"options": ["0", "1", "2"]}))
        rig.hass.states.set("sensor.a_ev", 3680)
        rig.hass.states.set("sensor.b_ev", 0)
        for _ in range(3):
            await rig.tick()
        assert rig.coord._phase_believed.get("a") == 1
        rig.hass.states.set("select.a_psm", ("2", {"options": ["0", "1", "2"]}))
        rig.hass.states.set("sensor.a_ev", 11040)
        res = await rig.tick()
        amps_a = float(res["charger_a_commanded_current"])
        amps_b = float(res["charger_b_commanded_current"])
        assert amps_a == 16 and amps_b >= 6
        assert rig.coord._peak_committed_w_per_cycle == pytest.approx(
            amps_a * 3 * 230 + amps_b * 3 * 230)

    def test_no_credit_reads_the_device_count(self):
        """Every credit in the charger loop is priced on the view's count:
        no ``phases=<x>.phases`` and no ``× ev_dev.phases``."""
        src = textwrap.dedent(inspect.getsource(SEMCoordinator))
        tree = ast.parse(src)
        bad = [k.lineno for n in ast.walk(tree) if isinstance(n, ast.Call)
               for k in n.keywords
               if k.arg == "phases" and isinstance(k.value, ast.Attribute)
               and k.value.attr == "phases"]
        assert bad == []
        assert not reads_attribute(SEMCoordinator, "ev_dev", "phases")


def test_the_budget_call_passes_phases_and_volts():
    src = textwrap.dedent(inspect.getsource(charger_cycle))
    tree = ast.parse(src)
    calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call)
             and getattr(n.func, "attr", "") == "calculate_canonical_ev_budget"]
    assert calls
    for c in calls:
        assert {"phases", "voltage"} <= {k.arg for k in c.keywords}
