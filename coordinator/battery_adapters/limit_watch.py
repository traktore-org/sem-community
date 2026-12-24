"""(#1544) Does the battery follow the discharge limit SEM wrote?

#915 asks whether the ENTITY kept the value. A setpoint for a forced
discharge keeps it too, and limits nothing: SEM wrote 250 W, the entity read
250 W, and the battery went on at 780 W. This is the #1362 question of the
hold select ("shows the hold, still discharges"), asked of the limit number,
with the same time. It only answers; it sends nothing.
"""
from __future__ import annotations

import time
from typing import Optional

from . import hold_select

#: "clearly above" the limit, in W: over the #1362 line (100 W), because a
#: limit is not a stop — a battery has a least power it can give, and the
#: inverter and the battery meter differ by their losses …
ABOVE_LIMIT_W = 300.0
#: … which grow with the power
ABOVE_LIMIT_SHARE = 0.25
#: the reading must have moved this often while above: a cloud reading that
#: stands still for minutes is one old number, not minutes of discharge
READINGS = 3
#: a battery AT its limit while the house buys this much is held by it. A
#: smaller limit (0 W) proves nothing: an empty battery gives nothing either
PROOF_IMPORT_W = 300.0
PROOF_LIMIT_W = 250.0
PROOF_NEAR_W = 100.0


class LimitWatch:
    """One battery's limit, asked once per cycle."""

    def __init__(self) -> None:
        self._limit: Optional[float] = None
        self._forget()

    def _forget(self) -> None:
        self._kind: Optional[bool] = None
        self._since = 0.0
        self._last: Optional[float] = None
        self._moved = 0

    def stop(self) -> None:
        """No limit of SEM's is in force and shown: nothing to ask."""
        self._limit = None
        self._forget()

    def step(self, limit_w: float, pack_w: Optional[float],
             import_w: Optional[float] = None) -> Optional[bool]:
        """``limit_w`` in force and shown; ``pack_w`` this battery's power
        (below 0 is discharge). False: it gives clearly more, long enough.
        True: the limit holds it. None: not known (yet)."""
        if self._limit is not None and limit_w < self._limit - 1.0:
            self._forget()                  # a new, lower limit: a ramp
        self._limit = limit_w
        if pack_w is None:
            return None                     # no reading keeps the count
        gives = -pack_w
        kind: Optional[bool] = None
        if gives > limit_w + max(ABOVE_LIMIT_W, ABOVE_LIMIT_SHARE * limit_w):
            kind = False
        elif (limit_w >= PROOF_LIMIT_W and import_w is not None
              and import_w > PROOF_IMPORT_W
              and abs(gives - limit_w) <= PROOF_NEAR_W):
            kind = True
        now = time.monotonic()
        if kind is None or kind is not self._kind:
            self._forget()
            self._kind, self._since, self._last = kind, now, pack_w
            return None
        if pack_w != self._last:
            self._moved, self._last = self._moved + 1, pack_w
        if (now - self._since < hold_select.DISCHARGE_REFUSE_S
                or self._moved < READINGS):
            return None
        return kind
