"""#1506 — save the battery for the dearest hours: this cycle's fact.

With "House as a battery sink" on, SEM keeps the pack in the hours the
tariff calls cheap and spends it in every other hour, in time order. A small
pack is then empty in a mid-priced morning hour, long before the dearest
hour of the evening.

When the pack cannot cover all the house needs until the sun refills it,
its energy is worth most in the dearest of those hours. This module finds
the price from which the pack is spent (``cut_price``) and the dearest
price it reaches (``top_price``); an hour below the cut, and clearly below
the top, is SAVED: the house buys and the pack waits.

The forecast of the house is a guess, and a hold on a wrong guess costs
money: the house buys while the pack still ends the window full. So only
half of the expected need is counted (``NEED_TRUST``).

    track   SaveForDearTracker.update()   → SaveForDear     (this file)
    decide  sink_verdicts.sink_verdicts   → the house verdict, HELD
            decide_battery                → LIMIT_DISCHARGE 0 W
    act     actuate_battery               → the adapter

The plan's battery walk reads the same ``SaveForDear`` and asks the same
question of each slot (``saves``), so plan and live cannot differ on it.

It only adds holds: an hour the tariff calls cheap is kept by the old rule
as before, and is not counted as a need here.

Unknown inputs decide nothing: a pack level that was not read, no price
beyond the current slot, a price missing on the way, a sun forecast that
does not reach a daylight hour. "Could not ask" is never "no need".

State kept here, and why: the answer for the current price slot stands
until that slot ends, so the hold does not switch back and forth inside a
slot while the pack level and the house load move. A new slot is decided
fresh. After a "could not ask" the slots are not gathered again for
``RETRY_AFTER``: an unread forecast does not come back within seconds.

Pure: the coordinator feeds the clock, the price slots with the house and
the sun in each, and the energy above the reserve.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Dict, Optional, Sequence

#: A slot is saved only when its price is this share below the dearest
#: price the pack reaches (``top_price``), the hour it is saved FOR. Two
#: hours a few per cent apart are the same price for this purpose: the pack
#: is not held back for a gain that small. (``dear_hold.DEAR_HOLD_BAND`` is
#: a share of the pack's capacity, a different thing.)
SAVE_PRICE_BAND = 0.05

#: The share of each slot's expected need that is counted, both to ask "is
#: the pack short?" and to hand its energy out. The hold must still be right
#: when the house uses half of what is expected: then a pack that looked
#: short covers everything, and a held hour was bought for nothing.
NEED_TRUST = 0.5

#: After a "could not ask" the inputs are not gathered again for this long.
RETRY_AFTER = timedelta(minutes=5)

#: Energy below this is none (float noise), in kWh.
_EPS_KWH = 1e-6


@dataclass(frozen=True)
class PriceSlot:
    """One coming price slot. ``house_kwh`` and ``sun_kwh``: what the house
    is expected to draw and the sun to give in it (``None``: nobody can
    say). ``kept_anyway``: the tariff calls the slot cheap, so the house
    sink keeps the pack there already."""
    start: datetime
    end: datetime
    price: Optional[float] = None
    house_kwh: Optional[float] = None
    sun_kwh: Optional[float] = None
    kept_anyway: bool = False


@dataclass(frozen=True)
class SaveForDear:
    """This cycle's fact for saving the pack for the dearest hours.

    ``cut_price``: the price of the cheapest slot the pack still reaches
    when its energy goes to the dearest slots first. ``top_price``: the
    dearest price among those slots. ``window_end``: where the sun covers
    the house again (or the known prices end); nothing is saved from there
    on. ``dearer_from``: the start of the next slot at or above the cut,
    the hour the pack is saved for.

    The default is "nothing to save": the switch is off, the pack covers
    the whole window, or an input was not read."""
    cut_price: Optional[float] = None
    window_end: Optional[datetime] = None
    dearer_from: Optional[datetime] = None
    top_price: Optional[float] = None

    def saves(self, price: Optional[float], start: Optional[datetime]) -> bool:
        """Is a slot that starts at ``start`` and costs ``price`` saved?
        THE rule, for both readers: the live verdict asks it with the price
        now, the plan with each slot's own.

        Below the cut (a slot AT the cut is the last one the pack reaches,
        and stays spendable), and below the top by the band: is the gain
        worth it against the hour the pack is saved for."""
        if (self.cut_price is None or self.window_end is None
                or price is None or start is None):
            return False
        try:
            if not start < self.window_end:
                return False
            cut = float(self.cut_price)
            top = cut if self.top_price is None else float(self.top_price)
            return (float(price) < cut
                    and float(price) < top - SAVE_PRICE_BAND * abs(top))
        except (TypeError, ValueError):  # a price or time that cannot be compared saves nothing
            return False

    def verdict_inputs(self, price: Optional[float],
                       now: datetime) -> Dict[str, Any]:
        """The keyword inputs ``sink_verdicts`` takes for this hold; ``{}``
        when this hour is not saved, so the verdict is built as before."""
        if not self.saves(price, now):
            return {}
        return {"saved_for_dearer": True, "dearer_from": self.dearer_from}

    def signature(self) -> tuple[Any, ...]:
        """What the plan's signature follows: a new cut is a new plan."""
        return (None if self.cut_price is None else round(self.cut_price, 4),
                None if self.top_price is None else round(self.top_price, 4),
                self.window_end.isoformat() if self.window_end else None)


NOTHING = SaveForDear()


def _decide(now: datetime, slots: Sequence[PriceSlot],
            spendable_kwh: Optional[float]) -> Optional[SaveForDear]:
    """The fact for ``now``, or ``None`` when an input was not read."""
    if spendable_kwh is None or not math.isfinite(float(spendable_kwh)):
        return None
    ahead = sorted((s for s in slots if s.end > now), key=lambda s: s.start)
    # no price for this hour, or none beyond it: nothing to compare
    if len(ahead) < 2 or ahead[0].start > now:
        return None
    # the window: (start, price, what the house asks of the pack)
    window: list[tuple[datetime, float, float]] = []
    window_end = ahead[-1].end
    prev_end: Optional[datetime] = None
    for s in ahead:
        if prev_end is not None and s.start != prev_end:
            return None                     # a slot without a price on the way
        if s.price is None or s.house_kwh is None or s.sun_kwh is None:
            return None
        house, sun = float(s.house_kwh), float(s.sun_kwh)
        if not (math.isfinite(float(s.price)) and math.isfinite(house)
                and math.isfinite(sun)):
            return None                     # not a number: not read
        if sun > 0.0 and sun >= house:
            window_end = s.start            # the sun covers the house: refill
            break
        window.append((s.start, float(s.price), 0.0 if s.kept_anyway
                       else NEED_TRUST * max(0.0, house - sun)))
        prev_end = s.end
    wanted = [w for w in window if w[2] > _EPS_KWH]
    left = float(spendable_kwh)
    if (not wanted or left <= _EPS_KWH
            or left >= sum(w[2] for w in wanted) - _EPS_KWH):
        return NOTHING                      # the pack covers it all, or has nothing
    cut: Optional[float] = None
    top: Optional[float] = None
    # dearest first; of two at one price the earlier
    for _start, price, need in sorted(wanted, key=lambda w: (-w[1], w[0])):
        if left <= _EPS_KWH:
            break
        cut = price
        top = price if top is None else top
        left -= need
    if cut is None:
        return NOTHING
    later = [w[0] for w in window if w[0] > now and w[1] >= cut]
    return SaveForDear(cut_price=cut, window_end=window_end,
                       dearer_from=min(later) if later else None,
                       top_price=top)


def decide(*, now: datetime, slots: Sequence[PriceSlot],
           spendable_kwh: Optional[float]) -> SaveForDear:
    """The fact for ``now``. ``slots``: the coming price slots in any
    order, the current one included. ``spendable_kwh``: the pack's energy
    above its reserve (``None``: its level was not read). An input that
    was not read saves nothing."""
    try:
        return _decide(now, slots, spendable_kwh) or NOTHING
    except Exception:  # noqa: BLE001 — slots that cannot be compared save nothing
        return NOTHING


class SaveForDearTracker:
    """Tracks ``SaveForDear`` across cycles. One per coordinator."""

    def __init__(self) -> None:
        self._fact: SaveForDear = NOTHING
        self._until: Optional[datetime] = None
        self._retry_at: Optional[datetime] = None

    def standing(self, now: datetime) -> Optional[SaveForDear]:
        """The answer that stands at ``now``, or ``None`` when it is time
        to gather the inputs: the one decided earlier in this price slot,
        or nothing for ``RETRY_AFTER`` after a "could not ask". Asked
        first, so the inputs are gathered once per slot."""
        try:
            if self._until is not None and now < self._until:
                return self._fact
            if self._retry_at is not None and now < self._retry_at:
                return NOTHING
        except TypeError:  # naive vs aware: decide again
            pass
        return None

    def update(self, *, now: datetime, enabled: bool,
               slots: Sequence[PriceSlot],
               spendable_kwh: Optional[float]) -> SaveForDear:
        """This cycle's value. ``enabled``: the house sink switch is on and
        the tariff is one this rule reads. Off forgets the standing
        answer."""
        if not enabled:
            self._fact, self._until, self._retry_at = NOTHING, None, None
            return NOTHING
        kept = self.standing(now)
        if kept is not None:
            return kept
        self._until = self._retry_at = None
        if spendable_kwh is None:
            # the pack level was not read: nothing was gathered, so the
            # next cycle asks again
            self._fact = NOTHING
            return NOTHING
        try:
            fact = _decide(now, slots, spendable_kwh)
            ends = [s.end for s in slots if s.start <= now < s.end]
        except Exception:  # noqa: BLE001 — slots that cannot be compared save nothing
            fact, ends = None, []
        if fact is None or not ends:
            # could not ask: nothing is saved, and the slots are not
            # gathered again before ``RETRY_AFTER``
            self._fact, self._retry_at = NOTHING, now + RETRY_AFTER
            return NOTHING
        self._fact, self._until = fact, min(ends)
        return fact
