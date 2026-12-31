"""(#1521) The screen shows the Legionella interval SEM counts with.

Never saved, the number entity showed 72 h and the controller ran at 168 h.
"""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_every_default_of_the_interval_is_the_same():
    shown = re.search(r'"legionella_interval_hours": (\d+),',
                      (ROOT / "number.py").read_text(encoding="utf-8"))
    used = [float(v) for f in ("__init__.py", "coordinator/coordinator.py")
            for v in re.findall(
                r'"hot_water_legionella_interval_hours", ([\d.]+)\)',
                " ".join((ROOT / f).read_text(encoding="utf-8").split())
                .replace(" )", ")"))]
    assert shown is not None and len(used) == 2
    assert {float(shown.group(1)), *used} == {168.0}
