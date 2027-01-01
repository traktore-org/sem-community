"""(#1166, #1600) A pack's own end-of-charge level: one check, every reader.

The user may pick the entity that holds the level where the inverter stops
charging the pack (one per battery; the coordinator's ``_charge_end_soc``
reads it). SEM only reads it. Force charge ends from it (#1166), and the
battery night counts the pack full at it (#1600). Both ask here whether a
reading is a level at all, and how far under it a stopped pack reads, so
the two never disagree.

Pure: no Home Assistant import.
"""
from __future__ import annotations

import math
from typing import Any, Optional

#: No inverter offers an end of charge below this. Such a reading is a wrong
#: entity (a reserve, a floor), and it is not used.
END_MIN_SOC = 50.0

#: A pack its inverter stops at its level reads up to this many points under
#: it (whole-percent sensors, a BMS that stops a little early).
END_MARGIN = 2.0


def charge_end_level(end_soc: Any) -> Optional[float]:
    """The pack's own end-of-charge level in %, or ``None`` when the reading
    is none: unset, not a number, not finite, or outside 50–100 %."""
    if end_soc is None or isinstance(end_soc, bool):
        return None
    try:
        end = float(end_soc)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(end) or not END_MIN_SOC <= end <= 100.0:
        return None
    return end
