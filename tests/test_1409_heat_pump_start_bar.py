"""#1409 — a heat pump's boost waits for the spare sun of its own rating.

@R4ndyyyy's NIBE (a sunny day, 2.8 kW spare) never boosted: the card said
"rated 6.0 kW", and SEM waits until the spare sun covers the rating. With
2 kW it boosts. Pinned through the real surplus pass.

Found on the way: the heat pump's start bar was a fixed 2000 W default
(``min_power_threshold``), next to a rating the user sets. Setup hands only
the rating, so an 800 W pump waited for 2 kW of sun. Every other device
derives the bar from its rating (``min_power_threshold or rated_power``);
the heat pump restated the rating's default as a second literal
(class 46(a), the duplicated default).
"""
from __future__ import annotations

import ast
from pathlib import Path

import pytest

from custom_components.solar_energy_management.coordinator.surplus_controller import (
    SurplusController,
)
from custom_components.solar_energy_management.devices.heat_pump_controller import (
    HeatPumpController,
)
from custom_components.solar_energy_management.tests.test_1062_hot_water_fields import (
    _Hass,
)

_ROOT = Path(__file__).resolve().parents[1]


def _pump(hass, **kw):
    hass.set("switch.sg1", "off")
    hass.set("switch.sg2", "off")
    hp = HeatPumpController(hass, relay1_entity_id="switch.sg1",
                            relay2_entity_id="switch.sg2", **kw)
    hp._boot_adoption_pending = False
    sc = SurplusController(hass)
    sc.register_device(hp)
    return sc, hp


async def _sun(sc, watts, n=4):
    for _ in range(n):
        await sc.update(watts)


@pytest.mark.asyncio
class TestTheBoostWaitsForTheRating:

    async def test_the_reporters_six_kw_waits_on_2_8_kw(self):
        sc, hp = _pump(_Hass(), rated_power=6000.0)
        await _sun(sc, 2800.0)
        assert not hp.is_active
        intent = sc.load_intent(hp.device_id)
        assert intent["on"] is False
        # the pump itself waits for its rating; it is no longer asked to
        # start at 2000 W and then cancelled by the walk ("surplus_short")
        assert intent["code"] == "no_source"

    async def test_two_kw_boosts_on_2_8_kw(self):
        sc, hp = _pump(_Hass(), rated_power=2000.0)
        await _sun(sc, 2800.0)
        assert hp.is_active
        assert sc.load_intent(hp.device_id)["source"] == "solar"

    async def test_a_small_pump_boosts_on_its_own_power(self):
        # the old fixed 2000 W bar kept this pump off
        sc, hp = _pump(_Hass(), rated_power=800.0)
        await _sun(sc, 1500.0)
        assert hp.is_active, "an 800 W pump waited for 2 kW of sun"

    async def test_a_small_pump_still_waits_below_its_power(self):
        sc, hp = _pump(_Hass(), rated_power=800.0)
        await _sun(sc, 600.0)
        assert not hp.is_active


class TestTheBarIsTheRating:

    def test_the_rating_sets_the_bar(self):
        for rated in (800.0, 2000.0, 3500.0, 6000.0):
            hp = HeatPumpController(_Hass(), rated_power=rated)
            assert hp.min_power_threshold == rated

    def test_zero_config_is_unchanged(self):
        hp = HeatPumpController(_Hass())
        assert (hp.rated_power, hp.min_power_threshold) == (2000.0, 2000.0)

    def test_no_rating_keeps_the_old_bar(self):
        # a 0 or broken rating must not make the bar 0 (start on any pool)
        for bad in (0, 0.0, -5.0, None):
            hp = HeatPumpController(_Hass(), rated_power=bad)
            assert (hp.rated_power, hp.min_power_threshold) == (2000.0, 2000.0)

    def test_a_bar_given_on_purpose_still_wins(self):
        hp = HeatPumpController(_Hass(), rated_power=3000.0,
                                min_power_threshold=1200.0)
        assert hp.min_power_threshold == 1200.0

    def test_setup_hands_the_rating_and_no_bar(self):
        """The setup call builds the pump from the row's rating; a bar
        passed there would be a second copy of it again."""
        tree = ast.parse((_ROOT / "__init__.py").read_text(encoding="utf-8"))
        calls = [n for n in ast.walk(tree)
                 if isinstance(n, ast.Call)
                 and getattr(n.func, "id", None) == "HeatPumpController"]
        assert calls, "the setup no longer builds HeatPumpController"
        for call in calls:
            names = {k.arg for k in call.keywords}
            assert "rated_power" in names
            assert "min_power_threshold" not in names


def _device_init_defaults():
    """Every ``min_power_threshold`` default in a device constructor."""
    for path in sorted((_ROOT / "devices").glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for fn in ast.walk(tree):
            if not (isinstance(fn, ast.FunctionDef) and fn.name == "__init__"):
                continue
            args = fn.args.args
            defaults = fn.args.defaults
            for arg, default in zip(args[len(args) - len(defaults):], defaults,
                                    strict=True):
                if arg.arg == "min_power_threshold":
                    yield f"{path.name}:{fn.lineno}", default
            for arg, default in zip(fn.args.kwonlyargs, fn.args.kw_defaults,
                                    strict=True):
                if arg.arg == "min_power_threshold" and default is not None:
                    yield f"{path.name}:{fn.lineno}", default


def _zero(node):
    return isinstance(node, ast.Constant) and node.value in (0, 0.0)


def test_no_device_restates_a_start_bar():
    """Class 46(a) guard: a device's start bar defaults to 0 (= its
    rating), never to a number of its own beside the rating's default."""
    found = list(_device_init_defaults())
    names = {where.split(":")[0] for where, _ in found}
    assert {"base.py", "heat_pump_controller.py",
            "power_setpoint.py"} <= names, found
    bad = [(where, ast.unparse(d)) for where, d in found if not _zero(d)]
    assert not bad, f"a start bar restated as a literal: {bad}"


def test_no_start_bar_literal_is_passed_or_set():
    """…nor handed in as a literal (``min_power_threshold=2000.0`` in a
    call) or set as one (``self.min_power_threshold = 2000.0``) by a
    device or by setup."""
    bad = []
    for path in [*sorted((_ROOT / "devices").glob("*.py")),
                 _ROOT / "__init__.py"]:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                for kw in node.keywords:
                    if (kw.arg == "min_power_threshold"
                            and isinstance(kw.value, ast.Constant)
                            and not _zero(kw.value)):
                        bad.append(f"{path.name}:{node.lineno}")
            elif isinstance(node, ast.Assign):
                for target in node.targets:
                    if (isinstance(target, ast.Attribute)
                            and target.attr == "min_power_threshold"
                            and isinstance(node.value, ast.Constant)
                            and not _zero(node.value)):
                        bad.append(f"{path.name}:{node.lineno}")
    assert not bad, f"a start bar written as a number: {bad}"
