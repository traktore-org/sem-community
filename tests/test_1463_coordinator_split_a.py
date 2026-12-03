"""(#1463) Plan assembly and analytics bookkeeping live in their own modules.

``coordinator.py`` had grown past 20,000 lines. The plan assembly
(``_shadow_energy_plan`` and friends) moved to ``energy_plan_assembly.py``
and the analytics bookkeeping to ``analytics_cycle.py``, as mixins of
``SEMCoordinator``. These tests keep them there, and keep the one rule
that made the move a pure move: the moved code reads every
coordinator-module name through ``_c`` (the coordinator module) at call
time, so nothing binds a second copy that a patch or a reload would miss.
"""
from __future__ import annotations

import ast
from pathlib import Path

PKG = Path(__file__).resolve().parent.parent
COORD = PKG / "coordinator" / "coordinator.py"

MOVED = {
    "energy_plan_assembly.py": ("EnergyPlanAssemblyMixin", {
        "_shadow_energy_plan", "_energy_plan_demand_signature",
        "_energy_plan_tick", "_compose_tomorrow_preview"}),
    "analytics_cycle.py": ("AnalyticsCycleMixin", {
        "_update_analytics_phases", "_record_forecast_horizons"}),
    "battery_cycle.py": ("BatteryCycleMixin", {
        "_finish_manual_battery_modes", "_run_battery_pipeline",
        "_update_battery_session_tracking"}),
    "charger_cycle.py": ("ChargerCycleMixin", {
        "_track_charger_sessions", "_build_charging_context",
        "_update_ev_intelligence", "_build_per_charger_intelligence"}),
}


def _tree(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"))


def _class(tree: ast.Module, name: str) -> ast.ClassDef:
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == name:
            return node
    raise AssertionError(f"class {name} not found")


def _methods(cls: ast.ClassDef) -> set[str]:
    return {n.name for n in cls.body
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}


def test_the_moved_methods_are_not_back_in_coordinator_py():
    coord = _methods(_class(_tree(COORD), "SEMCoordinator"))
    for _module, (_mixin, names) in MOVED.items():
        back = names & coord
        assert not back, f"moved method(s) defined in coordinator.py again: {back}"


def test_each_mixin_holds_its_methods_and_the_coordinator_inherits_it():
    bases = {ast.unparse(b) for b in _class(_tree(COORD), "SEMCoordinator").bases}
    for module, (mixin, names) in MOVED.items():
        tree = _tree(PKG / "coordinator" / module)
        assert _methods(_class(tree, mixin)) >= names, module
        assert mixin in bases, f"SEMCoordinator does not inherit {mixin}"


def test_the_mixins_read_coordinator_names_through_the_module():
    """No ``from .coordinator import X``: a bound copy would not see a patch
    on coordinator.py, and would import before coordinator.py finished."""
    for module in MOVED:
        tree = _tree(PKG / "coordinator" / module)
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module == "coordinator" \
                    and node.level == 1:
                raise AssertionError(f"{module}: imports names from coordinator.py")
            if isinstance(node, ast.ImportFrom) and node.module is None \
                    and node.level == 1:
                for alias in node.names:
                    assert alias.name != "coordinator" or alias.asname == "_c", module


def test_a_seeded_back_move_is_caught():
    tree = _tree(COORD)
    cls = _class(tree, "SEMCoordinator")
    cls.body.append(ast.parse("def _energy_plan_tick(self):\n    pass\n").body[0])
    assert "_energy_plan_tick" in _methods(cls)
    names = MOVED["energy_plan_assembly.py"][1]
    assert names & _methods(cls), "the guard would not see a method moved back"
