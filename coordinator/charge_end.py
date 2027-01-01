"""(#1166, #1600) A pack's own end-of-charge level: one check, every reader.

The user may pick the entity that holds the level where the inverter stops
charging the pack (one per battery; the coordinator's ``_charge_end_soc``
reads it). SEM only reads it. Force charge ends from it (#1166), and the
battery night counts the pack full at it (#1600). Both ask here whether a
reading is a level at all, and how far under it a stopped pack reads, so
the two never disagree.

(#1601) The room the sun still has in the packs counts up to it too, once
the pack has shown it stops there (``fleet_top_pct``, ``room_to_top_kwh``):
the plan, the hold for the dear hour and the refill budget all read it.

Pure: no Home Assistant import.
"""
from __future__ import annotations

import math
from typing import Any, Optional, Sequence, Tuple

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


def fleet_top_pct(packs: Sequence[Tuple[Any, Any]]) -> float:
    """(#1601) The level, in % of the whole battery, up to which the packs
    still take charge.

    ``packs`` holds ``(top, size)`` per pack: its top in % (its own end of
    charge, or 100) and its kWh. The tops are weighted by size, as the
    total level is. Sizes that are not all known: the highest top, so a
    doubt never counts less room than before. Nothing to read: 100."""
    tops, sizes = [], []
    for item in packs or ():
        try:
            top, size = item
            t = float(top)
        except (TypeError, ValueError):
            return 100.0
        if not math.isfinite(t) or not END_MIN_SOC <= t <= 100.0:
            return 100.0
        tops.append(t)
        try:
            kwh = float(size)
        except (TypeError, ValueError):
            kwh = 0.0
        sizes.append(kwh if math.isfinite(kwh) and kwh > 0 else 0.0)
    if not tops:
        return 100.0
    if all(kwh > 0 for kwh in sizes):
        return sum(t * kwh for t, kwh in zip(tops, sizes, strict=True)) / sum(sizes)
    return max(tops)


def room_to_top_kwh(capacity_kwh: Any, soc_pct: Any,
                    top_pct: Any = 100.0) -> Optional[float]:
    """(#1601) What the packs can still take, in kWh: from ``soc_pct`` up to
    ``top_pct`` of ``capacity_kwh``, never below 0. ``None`` when the size
    or the level is no number. A top that is no level counts 100 %."""
    try:
        cap = float(capacity_kwh)
        soc = float(soc_pct)
    except (TypeError, ValueError):
        return None
    if not (math.isfinite(cap) and math.isfinite(soc)) or cap <= 0:
        return None
    top = top_pct_or_full(top_pct)
    return cap * max(0.0, top - min(100.0, max(0.0, soc))) / 100.0


def top_pct_or_full(top_pct: Any) -> float:
    """(#1601) ``top_pct`` when it is a level (50–100 %), else 100."""
    if top_pct is None or isinstance(top_pct, bool):
        return 100.0
    try:
        top = float(top_pct)
    except (TypeError, ValueError):
        return 100.0
    return top if math.isfinite(top) and END_MIN_SOC <= top <= 100.0 else 100.0
