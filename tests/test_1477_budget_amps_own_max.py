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

    async def test_the_cycle_passes_the_chargers_maximum(self):
        """Over 12 kW of sun on a 10 A charger: 10 A. Without the
        charger's maximum the amps read the default, over 17 A (review)."""
        rig = _sun_rig(_charger(mode="solar_only", ev_max_current=10))
        for _ in range(2):
            res = await rig.tick()
        assert res["available_power"] >= 12_000
        assert res["calculated_current"] == 10

    async def test_the_control_numbers_own_max_holds(self):
        """Set to 32 A, but its control number goes to 16 A only: 16 A
        (#536, #678 — the hardware's limit is the view's)."""
        rig = _sun_rig(_charger(mode="solar_only", ev_max_current=32))
        rig.hass.states.set("number.zap_current", ("0", {"max": 16}))
        for _ in range(2):
            res = await rig.tick()
        assert res["available_power"] >= 12_000
        assert res["calculated_current"] == 16

    async def test_a_32_a_charger_on_sun_passes_16_a(self):
        rig = _sun_rig(_charger(mode="solar_only", ev_max_current=32))
        for _ in range(2):
            res = await rig.tick()
        assert res["available_power"] >= 12_000
        assert res["calculated_current"] == math.floor(
            res["available_power"] / 690) > 16


def _sun_rig(charger):
    """20 kW of sun, the car taking 17 kW and 1.5 kW going out: well over
    12 kW the car may take. A full battery asks for none."""
    return _day_rig([charger], solar=20_000, grid=-1_500, soc=95, ev=17_000)


# ── the what-if takes the same default ────────────────────────────────

class TestTheWhatIf:

    def test_an_unset_charger_is_the_one_default(self):
        """The battery what-if capped an unset charger at 16 A (11 kW)
        while the live budget reads 32 A."""
        from custom_components.solar_energy_management.analytics.simulation import (
            ev_retime,
        )
        lim = ev_retime.ChargerLimits.from_config({})
        assert lim.max_kw == pytest.approx(
            DEFAULT_MAX_CHARGING_CURRENT * 3 * 230 / 1000)
        assert ev_retime.DEFAULT_MAX_A == DEFAULT_MAX_CHARGING_CURRENT

    def test_a_set_charger_keeps_its_value(self):
        from custom_components.solar_energy_management.analytics.simulation import (
            ev_retime,
        )
        lim = ev_retime.ChargerLimits.from_config(
            {"ev_chargers": [{"ev_max_current": 16, "ev_phases": 1}]})
        assert lim.max_kw == pytest.approx(16 * 230 / 1000)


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


# ── the primary view's hardware limit (class 74) ──────────────────────

class TestThePrimaryHardwareMax:
    """``_primary_hardware_max_a`` read ``effective_max_current`` — a
    METHOD — as a value. ``float()`` of the bound method raised, so it
    returned None on every real device since #678, and the primary view
    never had the control number's own max. Found by this fix's review:
    the budget's amps read that view."""

    def _rig(self, ent_max=None):
        rig = _sun_rig(_charger(mode="solar_only", ev_max_current=32))
        if ent_max is not None:
            rig.hass.states.set("number.zap_current", ("0", {"max": ent_max}))
        return rig

    def test_a_real_device_gives_its_control_numbers_max(self):
        rig = self._rig(ent_max=16)
        cfg = rig.coord.config["ev_chargers"][0]
        assert rig.coord._primary_hardware_max_a(cfg) == 16.0

    def test_no_control_max_gives_the_configured_max(self):
        rig = self._rig()
        cfg = rig.coord.config["ev_chargers"][0]
        assert rig.coord._primary_hardware_max_a(cfg) == 32.0

    def test_a_method_that_raises_gives_the_configured_max(self):
        """A reader in the cycle never raises: no answer from the device
        reads its configured max."""
        rig = self._rig(ent_max=16)
        dev = rig.coord._ev_devices["zap"]
        dev.hass = None                  # states.get → AttributeError
        cfg = rig.coord.config["ev_chargers"][0]
        assert rig.coord._primary_hardware_max_a(cfg) == 32.0

    def test_no_device_gives_none(self):
        rig = self._rig()
        rig.coord._ev_devices.clear()
        rig.coord._ev_device = None
        assert rig.coord._primary_hardware_max_a({"id": "zap"}) is None


def _device_method_names():
    """Plain methods of the device classes that no class in the package
    also holds as a property or attribute."""
    import pathlib

    root = pathlib.Path(__file__).resolve().parent.parent
    skip = {"tests", "scripts", "tools", "node_modules", ".git", "__pycache__"}

    def names(paths):
        meth, attr = set(), set()
        for p in paths:
            for c in ast.walk(ast.parse(p.read_text(encoding="utf-8"))):
                if not isinstance(c, ast.ClassDef):
                    continue
                for f in c.body:
                    if isinstance(f, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        deco = {getattr(d, "id", getattr(d, "attr", ""))
                                for d in f.decorator_list}
                        (attr if deco & {"property", "cached_property",
                                         "setter"} else meth).add(f.name)
                for n in ast.walk(c):
                    if isinstance(n, (ast.Assign, ast.AnnAssign)):
                        tg = n.targets if isinstance(n, ast.Assign) else [n.target]
                        for x in tg:
                            if isinstance(x, ast.Name):
                                attr.add(x.id)
                            elif isinstance(x, ast.Attribute):
                                attr.add(x.attr)
        return meth, attr

    files = [p for p in root.rglob("*.py")
             if not set(p.relative_to(root).parts) & skip]
    dev_meth, _ = names(sorted((root / "devices").glob("*.py")))
    _, all_attr = names(files)
    return root, files, {m for m in dev_meth - all_attr
                         if not m.startswith("__")}


def _methods_read_as_values(tree, methods):
    """``getattr(x, "<device method>", …)`` whose result is never called,
    never given to ``callable()`` and not only compared to None."""
    parents = {ch: n for n in ast.walk(tree) for ch in ast.iter_child_nodes(n)}
    out = []
    for n in ast.walk(tree):
        if not (isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
                and n.func.id == "getattr" and len(n.args) >= 2
                and isinstance(n.args[1], ast.Constant)
                and n.args[1].value in methods):
            continue
        par = parents.get(n)
        if isinstance(par, ast.Call) and par.func is n:
            continue                                  # getattr(...)()
        if isinstance(par, ast.Compare):
            continue                                  # a presence check
        if (isinstance(par, ast.Call) and isinstance(par.func, ast.Name)
                and par.func.id == "callable"):
            continue
        fn = par
        while fn is not None and not isinstance(
                fn, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            fn = parents.get(fn)
        ok = False
        if (isinstance(par, ast.Assign) and len(par.targets) == 1
                and isinstance(par.targets[0], ast.Name) and fn is not None):
            v = par.targets[0].id
            for m in ast.walk(fn):
                if isinstance(m, ast.Call) and isinstance(m.func, ast.Name) and (
                        m.func.id == v
                        or (m.func.id == "callable" and m.args
                            and isinstance(m.args[0], ast.Name)
                            and m.args[0].id == v)):
                    ok = True
        if not ok:
            out.append((n.lineno, n.args[1].value))
    return out


class TestNoDeviceMethodReadAsAValue:

    def test_every_device_method_read_by_getattr_is_called(self):
        root, files, methods = _device_method_names()
        assert "effective_max_current" in methods
        bad = []
        for p in files:
            tree = ast.parse(p.read_text(encoding="utf-8"))
            bad += [f"{p.relative_to(root)}:{line} {name}"
                    for line, name in _methods_read_as_values(tree, methods)]
        assert not bad, bad

    def test_the_check_finds_the_old_reader(self):
        old = ast.parse(textwrap.dedent("""
            def f(dev):
                val = getattr(dev, "effective_max_current", None)
                if val is None:
                    val = getattr(dev, "max_current", None)
                return float(val)
        """))
        assert _methods_read_as_values(old, {"effective_max_current"}) == [
            (3, "effective_max_current")]

    def test_the_check_takes_a_called_reader(self):
        new = ast.parse(textwrap.dedent("""
            def f(dev):
                val = getattr(dev, "effective_max_current", None)
                if callable(val):
                    val = val()
                return val
        """))
        assert _methods_read_as_values(new, {"effective_max_current"}) == []
