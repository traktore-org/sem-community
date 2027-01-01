"""#864 — the preventive half of peak defence: the 15-minute slot budget.

Demand tariffs bill the average grid import of a fixed CLOCK slot
(:00/:15/:30/:45). The load manager's reactive states (warning / shedding /
emergency, `features/load_management.py`) key off a rolling average — which
is the right instrument for restoring calm but structurally cannot protect
the billed metric: by the time the average crosses the target, the slot
average IS the peak. Live on PROD 29.08: an EV charged at 9.9 kW under a
6.0 kW target with the state reading `normal` throughout, and the month's
6.919 kW peak had already been set the day before by ordinary use.

This module is the bill's own arithmetic, kept pure for testability:

* :class:`PeakSlotTracker` integrates grid import over the CURRENT clock
  slot — aligned the way the utility aligns it, reset at the boundary.
* :func:`slot_allowed_import_w` answers "how much may the house import,
  on average, for the REST of this slot so the slot lands at the target".

`decide()` bounds the EV offer with that answer BEFORE writing it; the
reactive states stay untouched and senior (#747's emergency still idles
the charger outright).
"""
from __future__ import annotations

import math
from datetime import datetime
from typing import Optional, Any

SLOT_S: float = 900.0

# Integration step cap. A cycle is ~10 s; a gap beyond this (restart,
# stalled loop) is UNKNOWN consumption, and unknown must not be backfilled
# as the last sample's worth of watts — over-counting the slot would clamp
# the EV for a fault of ours, not of the house.
_MAX_STEP_S: float = 60.0

# End-of-slot bound. The naive remaining-budget division explodes as the
# denominator approaches zero: with budget left and 5 s remaining it would
# "allow" hundreds of kW — mathematically fine for the slot, but a step the
# offer-steadiness layer should never even see, and the next slot begins at
# the target anyway. Allowing three targets caps the burst while still
# letting a slot that ran cold spend its remainder.
_ALLOWANCE_CAP_FACTOR: float = 3.0


def slot_allowed_import_w(
    target_kw: float, imported_kwh: float, elapsed_s: float,
    slot_s: float = SLOT_S, blind: bool = False,
) -> Optional[float]:
    """Average import (W) the rest of the slot may carry to land on target.

    ``None`` when no positive target is configured — absence of a ceiling
    is not a ceiling of zero (`peak_limit_unlimited` installs).

    ``blind`` (#906): the meter could not be read this cycle, so the
    integral is a held estimate. A slot SEM cannot see may never be
    allowed MORE than the target itself — the burst allowance is for a
    slot the tracker actually watched. Spent stays spent either way.
    """
    if target_kw is None or target_kw <= 0:
        return None
    budget_kwh = float(target_kw) * (slot_s / 3600.0)
    remaining_kwh = budget_kwh - max(0.0, float(imported_kwh))
    if remaining_kwh <= 0:
        return 0.0
    remaining_s = max(1.0, slot_s - max(0.0, float(elapsed_s)))
    allowed_w = remaining_kwh * 3600.0 * 1000.0 / remaining_s
    cap = float(target_kw) * 1000.0 * (1.0 if blind else _ALLOWANCE_CAP_FACTOR)
    return min(allowed_w, cap)


#: (#1568) A pause with less room than this in the slot is no dip to wait
#: out. The stability layer then stops the car after its short grace (45 s)
#: instead of the user's disable delay (180 s). The stop reaches the wire
#: after that grace and the reconciler's four idle cycles (40 s), so the
#: line is those two and half a cycle: the stop lands as the room ends.
PEAK_ROOM_MIN_S: float = 90.0

#: (#1568) …and not in a slot's last two minutes. A stop needs about 85 s
#: to land; the next slot then begins with its own room, and the car would
#: be stopped, and started again, for a few hundredths of a kW.
PEAK_ROOM_SLOT_END_S: float = 120.0


def pause_cannot_wait(
    room_s: Optional[float], remaining_s: Optional[float],
    allowed_w: Optional[float], aim_w: Optional[float],
) -> bool:
    """(#1568) Is this peak pause one the slot cannot wait out?

    Three things, all of them: the slot SO FAR runs above its target
    (``allowed_w`` below ``aim_w``: as it goes, it lands over); the car's
    minimum uses up the room before a stop can land; and the slot does not
    end first. The first keeps a house load that switches on and off under
    the limit from stopping the car: its "on" minutes alone read as no
    room, while the slot as a whole has plenty. Any number not known:
    ``False``, and the caller waits as before."""
    if room_s is None or remaining_s is None or allowed_w is None or aim_w is None:
        return False
    return (float(room_s) < PEAK_ROOM_MIN_S
            and float(remaining_s) > PEAK_ROOM_SLOT_END_S
            and float(allowed_w) < float(aim_w))


def room_for_minimum_s(
    ev_allow_w: float, min_w: float, remaining_s: Optional[float],
) -> Optional[float]:
    """(#1568) Seconds the car can keep drawing its minimum before the slot
    can no longer land on its target.

    ``ev_allow_w`` is the average the car may draw over the REST of the slot
    (the allowance less the house), so ``ev_allow_w × remaining_s`` is the
    energy left for the car, and its minimum uses that up in this many
    seconds. ``None`` when the slot's remaining time is not known: nothing
    is said, and the caller waits as before."""
    if remaining_s is None or not math.isfinite(float(remaining_s)):
        return None
    if min_w <= 0.0:
        return None
    return max(0.0, float(ev_allow_w)) * max(0.0, float(remaining_s)) / float(min_w)


def below_shed_trigger_w(limit_w: float, hysteresis_kw: float) -> float:
    """(#638 finding 6, #1559) The most an allocation may fill: the limit
    minus the load manager's hysteresis.

    The load manager sheds when its 15-minute ROLLING average reaches the
    limit, and the car's shed is its minimum current (#747); it lets go as
    soon as the average is back under. An offer that fills the house to the
    limit itself puts that average on the shed line, so the car swung
    between its offer and its minimum every few minutes on a steady house
    (#1559: 24 A ↔ 8 A all night under a 5.5 kW limit). The plan and the
    live slot allowance both size against this ONE number — two copies of
    the subtraction is how they drifted a hysteresis band apart before.

    ``math.inf`` (unlimited) passes through; 0 stays 0 (no limit set); a
    limit smaller than the hysteresis gives 1 W, never 0 — 0 would read as
    "no limit" and turn a tight house into an unlimited one.
    """
    limit_w = float(limit_w)
    if limit_w > 0.0 and math.isfinite(limit_w):
        return max(1.0, limit_w - max(0.0, float(hysteresis_kw or 0.0)) * 1000.0)
    return limit_w


class PeakSlotTracker:
    """Import energy of the current billing slot, clock-aligned.

    ZOH integration of the previous sample over the elapsed step, split at
    the slot boundary so each slot owns exactly its own seconds. Negative
    import (export) accrues nothing — the bill never credits a slot.

    (#1069) It is also the ONE source of the billed peak: when a slot closes,
    its average is held for :meth:`pop_closed`, and the monthly peak books
    only closed slots. The load manager booked it from a free-sliding
    15-minute window, so 8 kW for ten minutes across a boundary read
    ~5.3 kW while the bill saw two slots of ~2.7 kW. A slot the tracker did
    not watch from its start (SEM started mid-slot) is never booked: its
    average is unknown, not low.
    """

    def __init__(self) -> None:
        self._last_t: Optional[datetime] = None
        self._last_w: float = 0.0
        self._slot_start: Optional[datetime] = None
        self.imported_kwh: float = 0.0
        #: (#906) True while the latest sample was unreadable — the integral
        #: is carrying the last VALID import across the gap (ZOH), not a 0.
        self.blind: bool = False
        #: (#1069) True while every second of the current slot was watched —
        #: it began while we were running and no gap passed the step cap.
        self.watched_from_start: bool = False
        self._closed: Optional[tuple[Any, ...]] = None

    @staticmethod
    def _slot_of(t: datetime) -> datetime:
        return t.replace(minute=(t.minute // 15) * 15, second=0, microsecond=0)

    @property
    def elapsed_s(self) -> float:
        if self._last_t is None or self._slot_start is None:
            return 0.0
        return max(0.0, (self._last_t - self._slot_start).total_seconds())

    def update(self, now: datetime, grid_import_w: Optional[float]) -> None:
        """``grid_import_w=None`` (#906) is a BLIND sample: the meter was
        unreadable. The last valid import is held across the gap — an
        unread meter is not a meter reading zero, and for the budget that
        defends the bill, zero is the optimistic direction (PROD 02.09: two
        dropouts inside a slot averaging 8 kW manufactured enough headroom
        for the guard to release at 5.9/6.0 kW)."""
        slot = self._slot_of(now)
        if self._slot_start is None:
            self._slot_start = slot
            # (#1069) a first sample ON the boundary watched the whole slot
            self.watched_from_start = now == slot
        if self._last_t is not None:
            raw_step = (now - self._last_t).total_seconds()
            if 0 < raw_step:
                step = min(raw_step, _MAX_STEP_S)
                w = max(0.0, self._last_w)
                if slot != self._slot_start:
                    # Split the step at the boundary: only the seconds
                    # inside the NEW slot survive the reset.
                    inside_new = min(step, (now - slot).total_seconds())
                    # (#1069) …and the seconds before it close the old slot —
                    # booked only when every second of it was watched: a gap
                    # past the step cap left seconds nobody measured.
                    seen = raw_step <= _MAX_STEP_S
                    if self.watched_from_start and seen:
                        tail_kwh = w * max(0.0, step - inside_new) / 3.6e6
                        self._closed = (
                            self._slot_start,
                            round((self.imported_kwh + tail_kwh)
                                  * 3600.0 / SLOT_S, 3),
                        )
                    self.imported_kwh = w * max(0.0, inside_new) / 3600.0 / 1000.0
                    self._slot_start = slot
                    self.watched_from_start = seen
                else:
                    self.imported_kwh += w * step / 3600.0 / 1000.0
                    if raw_step > _MAX_STEP_S:
                        self.watched_from_start = False   # (#1069) a hole
        self._last_t = now
        if grid_import_w is None:
            self.blind = True          # hold ``_last_w`` — ZOH over the gap
        else:
            self.blind = False
            self._last_w = float(grid_import_w or 0.0)

    def to_state(self) -> dict[str, Any]:
        """(#1069) What a restart needs to resume THIS slot."""
        return {
            "slot_start": self._slot_start.isoformat() if self._slot_start else None,
            "last_t": self._last_t.isoformat() if self._last_t else None,
            "last_w": float(self._last_w),
            "imported_kwh": float(self.imported_kwh),
            "watched_from_start": bool(self.watched_from_start),
        }

    def pop_closed(self) -> Optional[tuple[Any, ...]]:
        """``(slot_start, average_kw)`` of the slot that just closed, once."""
        closed, self._closed = self._closed, None
        return closed


def tracker_from_state(state: Any, now: datetime) -> PeakSlotTracker:
    """(#1069) A tracker resumed from its saved state — same slot only.

    A restart set the slot's import back to zero, and the guard then granted
    up to three times the limit for the rest of a slot that may already have
    been spent. Spent stays spent: the saved import comes back when the
    restart lands inside the same clock slot. The seconds HA was down are a
    hole — the next sample sees the gap and the slot is not booked as a
    monthly peak. Anything else (another slot, a broken state) is a fresh
    tracker, exactly as before.
    """
    tracker = PeakSlotTracker()
    try:
        slot_start = datetime.fromisoformat(state["slot_start"])
        last_t = datetime.fromisoformat(state["last_t"])
        if PeakSlotTracker._slot_of(now) != slot_start or last_t > now:
            return tracker
        tracker._slot_start = slot_start
        tracker._last_t = last_t
        tracker._last_w = max(0.0, float(state.get("last_w") or 0.0))
        tracker.imported_kwh = max(0.0, float(state.get("imported_kwh") or 0.0))
        tracker.watched_from_start = bool(state.get("watched_from_start"))
    except (KeyError, TypeError, ValueError, AttributeError):
        return PeakSlotTracker()
    return tracker


def clamp_import_command(
    desired_w: float,
    allowed_w: Optional[float],
    grid_import_w: float,
    own_grid_draw_w: float = 0.0,
    grid_import_known: bool = True,
    blind_others_w: Optional[float] = None,
) -> tuple[Any, ...]:
    """Bound one import-creating command by the slot allowance.

    The security-layer contract (29.08): peak management sits ABOVE every
    mode of every device — the limit lives at the power meter, so every
    import SEM commands is bounded by the same slot budget. ``allowed_w``
    is the whole house's remaining slot allowance; what everyone ELSE is
    importing right now is spoken for; ``own_grid_draw_w`` is this
    command's own current share of the import, credited back so a running
    command is not ratcheted down by its own draw.

    Returns ``(watts, was_clamped)``. ``None`` allowance = no ceiling
    configured (or the guard switched off) → pass through untouched.
    """
    if allowed_w is None:
        return float(desired_w), False
    # (#925 audit) A DARK METER PROVES NO HEADROOM. `grid_import_w` is the
    # reader's 0.0 fallback when the sensor was unreadable, and crediting
    # that as "nobody else is drawing" inflates headroom to the WHOLE slot
    # allowance — #906's defect ("headroom grew the longer the meter stayed
    # dark") recurring in a sibling call site the #906 fix did not cover.
    # The sibling that computes the slot CEILING gates on the same flag
    # correctly; this one, added in the same release, never received it.
    #
    # ``blind_others_w`` is the honest ESTIMATE of what else the slot is
    # carrying — the house's own held draw. This mirrors the charger-side
    # sibling (``decide.clamp_to_peak_slot``), which already got #906 right;
    # matching it matters more than being differently conservative, because
    # two implementations of one rule is how the gap appeared in the first
    # place. With no estimate available it degrades to granting nothing,
    # which declines a new grid-funded START and touches nothing running.
    if not grid_import_known:
        # None means NO ESTIMATE, which is not an estimate of zero. The
        # first draft defaulted it to 0.0 and its own test caught the
        # result immediately: headroom became the whole allowance and the
        # blind path handed out everything — the exact defect being fixed,
        # reintroduced by folding "unknown" into "none of it". Third time
        # today; the shape is genuinely seductive.
        if blind_others_w is None:
            return 0.0, True
        headroom_w = max(0.0, float(allowed_w)
                         - max(0.0, float(blind_others_w)))
        if float(desired_w) <= headroom_w:
            return float(desired_w), False
        return headroom_w, True
    gi = max(0.0, float(grid_import_w or 0.0))
    others_w = max(0.0, gi - min(max(0.0, float(own_grid_draw_w or 0.0)), gi))
    headroom_w = max(0.0, float(allowed_w) - others_w)
    if float(desired_w) <= headroom_w:
        return float(desired_w), False
    return headroom_w, True


def cover_for_peak_w(
    allowed_w: Optional[float],
    house_w: float,
    solar_w: float = 0.0,
) -> float:
    """Watts the battery must cover so the meter stays under the allowance.

    The mirror of :func:`clamp_import_command`. That one bounds a command
    that CREATES import; this one says how much of the import a HOLD has to
    take back. One slot budget, read from the other side.

    ``house_w - solar_w`` is what the meter buys for the house when the pack
    covers nothing — the house is served from the sun first, as everywhere
    else in SEM (``decide.self_consumption_surplus_w`` is the same
    subtraction). Deliberately NOT the meter's own total: that carries the
    car, and the pack's own charging, and each of those answers for itself
    against this same allowance (the EV offer, the cheap-hours top-up, the
    night charge). Sized from the total, the cover would make the pack pay
    for a car's breach — and the watts it freed would go straight into that
    car, whose clamp reads the lowered meter as room. The house's own draw
    is the one quantity with nobody else to answer for it.

    ``None`` allowance → 0.0. No ceiling is configured, so nothing has to be
    covered: absence of a ceiling is never a ceiling of zero.
    """
    if allowed_w is None:
        return 0.0
    house_import_w = max(0.0, float(house_w or 0.0)
                         - max(0.0, float(solar_w or 0.0)))
    return max(0.0, house_import_w - max(0.0, float(allowed_w)))
