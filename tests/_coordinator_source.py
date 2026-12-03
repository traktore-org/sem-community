"""(#1463) coordinator.py and the mixins split out of it, read as one source.

Plan assembly moved to ``energy_plan_assembly.py`` and analytics bookkeeping
to ``analytics_cycle.py``; both are mixins of ``SEMCoordinator``. A structure
test that asks "does the coordinator do X" reads all three files.
"""
from __future__ import annotations

import ast
import re
from pathlib import Path

PKG = Path(__file__).resolve().parent.parent
COORDINATOR_FILES = tuple(
    PKG / "coordinator" / name
    for name in ("coordinator.py", "energy_plan_assembly.py", "analytics_cycle.py",
                 "battery_cycle.py", "charger_cycle.py"))


# The mixins read every coordinator-module name as ``_c.<name>`` (so a patch
# on coordinator.py still reaches them). For a structure test that prefix is
# noise: without it the moved bodies read exactly as they did in
# coordinator.py.
_MODULE_PREFIX = re.compile(r"\b_c\.")


def coordinator_source() -> str:
    """The text of coordinator.py and its split-out mixins, in that order."""
    return "\n".join(_MODULE_PREFIX.sub("", p.read_text(encoding="utf-8"))
                     for p in COORDINATOR_FILES)


def coordinator_tree() -> ast.Module:
    return ast.parse(coordinator_source())
