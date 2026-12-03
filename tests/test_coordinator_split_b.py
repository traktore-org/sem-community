"""(#1463) The battery cycle and the charger work left ``coordinator.py``
for two mixins and must not come back: the coordinator file defines none of
the moved methods, each mixin defines its own set, and ``SEMCoordinator``
still has every one of them (through the mixins)."""
import ast
from pathlib import Path

_DIR = Path(__file__).resolve().parents[1] / "coordinator"

BATTERY = {"_finish_manual_battery_modes", "_run_battery_pipeline",
           "_update_battery_session_tracking"}
CHARGER = {"_track_charger_sessions", "_build_charging_context",
           "_update_ev_intelligence", "_build_per_charger_intelligence"}


def _class_methods(path: Path, cls: str) -> set:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    node = next(n for n in tree.body
                if isinstance(n, ast.ClassDef) and n.name == cls)
    return {f.name for f in node.body
            if isinstance(f, (ast.FunctionDef, ast.AsyncFunctionDef))}


def test_coordinator_py_defines_none_of_the_moved_methods():
    own = _class_methods(_DIR / "coordinator.py", "SEMCoordinator")
    assert not own & (BATTERY | CHARGER), own & (BATTERY | CHARGER)


def test_each_mixin_holds_its_methods():
    assert BATTERY <= _class_methods(_DIR / "battery_cycle.py",
                                     "BatteryCycleMixin")
    assert CHARGER <= _class_methods(_DIR / "charger_cycle.py",
                                     "ChargerCycleMixin")


def test_the_coordinator_still_has_them_all():
    from custom_components.solar_energy_management.coordinator.coordinator import (
        SEMCoordinator,
    )
    for name in BATTERY | CHARGER:
        assert callable(getattr(SEMCoordinator, name)), name
