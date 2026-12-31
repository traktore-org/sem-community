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
#: a limit near 0 W still lets a backup output be served from the battery
NEAR_ZERO_W = 100.0
ABOVE_NEAR_ZERO_W = 500.0
#: the reading must have moved this often while above: a cloud reading that
#: stands still for minutes is one old number, not minutes of discharge
READINGS = 3
#: a discharge this much lower at the end of the watch than at its start
#: (each the mean of a minute) is on its way down to the limit: a ramp
FALLING_W = 50.0
EDGE_S = 60.0


def _mean(values: list[float]) -> float:
    return sum(values) / len(values)


class LimitWatch:
    """One battery's limit, asked once per cycle. ``ignored`` is the answer.

    It turns True at most once from the moment a limit is in force until it
    is lifted, so the notice cannot blink."""

    def __init__(self) -> None:
        self.ignored = False
        self._said = False                  # …already, under this limit
        self._limit: Optional[float] = None
        self._blind_since: Optional[float] = None
        self.forget()

    def forget(self) -> None:
        """Begin the watch again."""
        self._above: Optional[bool] = None
        self._since = 0.0
        #: (time, W given), one per reading that moved
        self._gave: list[tuple[float, float]] = []

    def lifted(self) -> None:
        """No limit of SEM's is in force: nothing to ignore."""
        self.ignored = self._said = False
        self._limit = self._blind_since = None
        self.forget()

    def not_judged(self) -> None:
        """The entity shows another value, or the battery was not read. For
        as long as the watch itself: what the notice says is no longer known,
        so it goes."""
        now = time.monotonic()
        if self._blind_since is None:
            self._blind_since = now
        elif now - self._blind_since >= hold_select.DISCHARGE_REFUSE_S:
            self.ignored = False

    def step(self, limit_w: float, pack_w: Optional[float]) -> None:
        """``limit_w`` in force and shown; ``pack_w`` this battery's power
        (below 0 is discharge), None when it was not read."""
        if self._limit is not None:
            if limit_w < self._limit - 1.0:
                self.forget()               # a new, lower limit: a ramp
            elif limit_w > self._limit + 1.0:
                self.ignored = False        # the limit it ignored is gone
        self._limit = limit_w
        if pack_w is None:
            self.not_judged()
            return                          # no reading keeps the count
        self._blind_since = None
        gives = -pack_w
        margin = (ABOVE_NEAR_ZERO_W if limit_w < NEAR_ZERO_W
                  else max(ABOVE_LIMIT_W, ABOVE_LIMIT_SHARE * limit_w))
        above = gives > limit_w + margin
        now = time.monotonic()
        if above is not self._above:
            self.forget()
            self._above, self._since = above, now
        if not self._gave or gives != self._gave[-1][1]:
            self._gave.append((now, gives))
        if now - self._since < hold_select.DISCHARGE_REFUSE_S:
            return
        if not above:                       # idle, charging or obeying
            self.ignored = False
            self.forget()
            return
        if len(self._gave) <= READINGS:
            return
        first = _mean([w for t, w in self._gave
                       if t <= self._gave[0][0] + EDGE_S])
        last = _mean([w for t, w in self._gave
                      if t >= self._gave[-1][0] - EDGE_S])
        if first - last < FALLING_W and not self._said:
            self.ignored = self._said = True
        self.forget()                       # a ramp, or said: watch on
