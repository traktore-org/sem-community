"""The coordinator's source as one text: ``coordinator.py`` plus the mixin
modules its methods moved to (#1463: ``battery_cycle.py``,
``charger_cycle.py``). Structure tests that look for a ``SEMCoordinator``
method by name read this, so a method that moves to a mixin is still found.
Concatenated modules parse as one module; nothing else changes."""
from pathlib import Path

_COORD_DIR = Path(__file__).resolve().parents[1] / "coordinator"
COORDINATOR_FILES = ("coordinator.py", "battery_cycle.py", "charger_cycle.py")


def coordinator_source() -> str:
    return "\n\n".join((_COORD_DIR / f).read_text(encoding="utf-8")
                       for f in COORDINATOR_FILES)
