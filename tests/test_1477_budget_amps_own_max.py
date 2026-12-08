"""#1477 — budget amps never went above 16 A.

``FlowCalculator._watts_to_amps`` clamped every budget to a fixed 16 A, and
the charger's own maximum was not passed in. So ``sensor.sem_calculated_
current`` showed 16 A on a 32 A (or 22 kW) charger while the budget allowed
more. Since #1476 a one-phase charger's amps are read on one phase, so it
met that limit from 3.7 kW.

Class 46: a value with one owner (the charger's maximum, else
``DEFAULT_MAX_CHARGING_CURRENT``) restated as a literal at the site that
uses it. The ``NOW`` budget without an override took the same 16 A.

The cycle tests run the real cycle (``CycleRig``).
"""
from __future__ import annotations

import ast
import inspect
import math
import textwrap

import pytest

from custom_components.solar_energy_management.consts.core import (
    DEFAULT_MAX_CHARGING_CURRENT,
)
from custom_components.solar_energy_management.coordinator.flow_calculator import (
    EVBudgetStrategy,
    FlowCalculator,
)
from custom_components.solar_energy_management.coordinator.types import (
    PowerReadings,
)

from .ast_contracts import call_sites
from .test_1403_full_power_state import _charger, _day_rig


def _power(solar=0.0, home=0.0, soc=95.0):
    """Derived fields set directly, as in ``test_canonical_ev_budget``:
    ``calculate_derived`` would recompute the home from the balance."""
    p = PowerReadings(
        solar_power=solar, home_consumption_power=home,
        battery_power=0.0, battery_soc=soc, ev_power=0.0,
        ev_connected=True, grid_power=solar - home,
    )
    p.grid_export_power = max(0.0, solar - home)
    p.grid_import_power = 0.0
    p.battery_charge_power = 0.0
    p.battery_discharge_power = 0.0
    return p


def _budget(strategy, *, solar, max_a, phases=3, **kw):
    return FlowCalculator().calculate_canonical_ev_budget(
        _power(solar=solar), strategy=strategy, battery_soc=95.0,
        battery_auto_start_soc=90.0, battery_buffer_soc=70.0,
        phases=phases, voltage=230.0, max_current_a=max_a, **kw)


# ── the amps follow the charger's own maximum ─────────────────────────

class TestTheOwnMaximum:

    @pytest.mark.parametrize("strategy", [
        EVBudgetStrategy.SELF_CONSUMPTION,
        EVBudgetStrategy.SOLAR_ONLY,
        EVBudgetStrategy.MIN_PV,
        EVBudgetStrategy.BATTERY_ASSIST,
    ])
    def test_a_32_a_charger_passes_16_a_on_sun(self, strategy):
        """20 kW of sun on three phases is 28 A; it read 16 A."""
        b = _budget(strategy, solar=20_000, max_a=32)
        assert b.net_w >= 20_000
        assert b.current_a == min(32, math.floor(b.net_w / 690))
        assert b.current_a >= 28

    def test_one_phase_reaches_its_maximum(self):
        """7.5 kW on one phase: 32 A, not 16 A from 3.7 kW."""
        b = _budget(EVBudgetStrategy.SOLAR_ONLY, solar=7_500, max_a=32,
                    phases=1)
        assert b.current_a == 32

    def test_one_phase_between_16_and_32_a(self):
        b = _budget(EVBudgetStrategy.SOLAR_ONLY, solar=5_000, max_a=32,
                    phases=1)
        assert b.current_a == math.floor(5_000 / 230) == 21

    def test_a_16_a_charger_still_stops_at_16(self):
        b = _budget(EVBudgetStrategy.SOLAR_ONLY, solar=20_000, max_a=16)
        assert b.current_a == 16

    def test_a_lower_maximum_is_kept(self):
        """A charger set to 10 A (a shared supply) shows at most 10 A."""
        b = _budget(EVBudgetStrategy.SOLAR_ONLY, solar=20_000, max_a=10)
        assert b.current_a == 10

    def test_a_fraction_floors(self):
        """The amps stay under the budget: 13.5 A reads 13."""
        b = _budget(EVBudgetStrategy.SOLAR_ONLY, solar=20_000, max_a=13.5)
        assert b.current_a == 13

    def test_now_without_override_is_the_chargers_maximum(self):
        b = _budget(EVBudgetStrategy.NOW, solar=0, max_a=32, phases=1)
        assert b.net_w == 32 * 230
        assert b.current_a == 32

    def test_now_override_is_kept_and_clamped(self):
        """A Now cap above the maximum keeps its watts, amps stop at max."""
        b = _budget(EVBudgetStrategy.NOW, solar=0, max_a=16,
                    override_max_w=32 * 690)
        assert b.net_w == 32 * 690
        assert b.current_a == 16

    @pytest.mark.parametrize("bad", [None, 0, -5, "abc", float("nan"),
                                     float("inf")])
    def test_no_usable_maximum_reads_the_one_default(self, bad):
        b = _budget(EVBudgetStrategy.SOLAR_ONLY, solar=40_000, max_a=bad)
        assert b.current_a == DEFAULT_MAX_CHARGING_CURRENT
        n = _budget(EVBudgetStrategy.NOW, solar=0, max_a=bad)
        assert n.net_w == DEFAULT_MAX_CHARGING_CURRENT * 690

    def test_idle_stays_zero(self):
        b = _budget(EVBudgetStrategy.IDLE, solar=20_000, max_a=32)
        assert b.current_a == 0 and b.net_w == 0


# ── the real cycle ────────────────────────────────────────────────────

@pytest.mark.asyncio
class TestTheCycle:

    async def test_a_32_a_one_phase_charger_shows_32_a(self):
        """Always max on a 32 A one-phase charger: 7360 W and 32 A. The
        sensor read 16 A."""
        rig = _day_rig([_charger(mode="always_max", ev_phases=1,
                                 ev_max_current=32)], ev=7300)
        for _ in range(2):
            res = await rig.tick()
        assert res["available_power"] == 32 * 230
        assert res["calculated_current"] == 32

    async def test_a_32_a_three_phase_charger_shows_32_a(self):
        rig = _day_rig([_charger(mode="always_max", ev_max_current=32)],
                       ev=22000)
        for _ in range(2):
            res = await rig.tick()
        assert res["available_power"] == 32 * 690
        assert res["calculated_current"] == 32

    async def test_a_16_a_charger_still_shows_16_a(self):
        rig = _day_rig([_charger(mode="always_max")])
        for _ in range(2):
            res = await rig.tick()
        assert res["calculated_current"] == 16


# ── no literal ceiling, and every budget call passes the maximum ──────

class TestNoLiteralCeiling:

    def test_watts_to_amps_has_no_default_and_no_number(self):
        """The clamp takes the maximum it is given. A default, or a number
        in the clamp, is the 16 A this issue removed."""
        tree = ast.parse(textwrap.dedent(
            inspect.getsource(FlowCalculator._watts_to_amps)))
        fn = tree.body[0]
        assert [a.arg for a in fn.args.args][-1] == "max_a"
        assert not fn.args.defaults and not fn.args.kw_defaults
        for node in ast.walk(fn):
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                    and node.func.id in ("min", "max")):
                nums = [a.value for a in node.args
                        if isinstance(a, ast.Constant)
                        and isinstance(a.value, (int, float))]
                assert all(v == 0 for v in nums), nums

    def test_the_lint_finds_the_old_clamp(self):
        """The check above fails on the old body."""
        old = ast.parse("def f(w, v, p):\n    return max(0, min(16, w))\n")
        nums = []
        for node in ast.walk(old):
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                    and node.func.id in ("min", "max")):
                nums += [a.value for a in node.args
                         if isinstance(a, ast.Constant)]
        assert 16 in nums

    def test_every_budget_call_passes_the_maximum(self):
        sites = call_sites("calculate_canonical_ev_budget")
        assert sites, "no production budget call found"
        for rel, line, kws in sites:
            assert "max_current_a" in kws, f"{rel}:{line}"
            assert "phases" in kws and "voltage" in kws, f"{rel}:{line}"

    def test_the_now_default_reads_no_16(self):
        """The Now budget without an override took 16 × phases × volts."""
        src = inspect.getsource(FlowCalculator.calculate_canonical_ev_budget)
        tree = ast.parse(textwrap.dedent(src))
        for node in ast.walk(tree):
            if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mult):
                for side in (node.left, node.right):
                    assert not (isinstance(side, ast.Constant)
                                and side.value in (16, 16.0, 32, 32.0)), (
                        ast.unparse(node))
