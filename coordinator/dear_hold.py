"""#1362 — the hold through a one-price day: this cycle's facts.

Under a two-rate tariff a weekend holds one price. The tariff's level for
such a day is "flat" (#994): nothing waits for a cheaper hour there. The
battery hold waits for a DEARER one, the next weekday morning, and that
needs two facts the level does not carry:

* is this hour at the tariff's cheap RATE (the week's word, ``PriceView.
  rate_cheap_at``), and when does that rate end (``dear_rate_from``);
* does the sun that arrives BEFORE that dearer hour, after the house, still
  fit into the pack. Keeping a pack costs something only when it is too
  full to take that sun. Sun of a daylight that is not at the cheap rate
  from end to end (Monday's, on a Sunday night) arrives after the wait is
  over and counts as none.

This module TRACKS them, once per cycle, and leaves a value (``DearHold``).
It decides nothing and writes nothing:

    track   DearHoldTracker.update()          → DearHold       (this file)
    decide  sink_verdicts.keeps_for_dear_hour → the house verdict, HELD
            decide_battery                    → LIMIT_DISCHARGE 0 W
    act     actuate_battery                   → the adapter

The plan's battery walk reads the same ``DearHold`` (``night_sun_kwh``) and
asks the same two questions (``keeps_for_dear_hour``, ``sun_fits_pack``) of
each slot, so plan and live cannot differ on it (one reader per fact).

State kept here, and why: a hold that stands lets the sun outgrow the pack's
room by ``DEAR_HOLD_BAND`` before it lets go, so a forecast that moves by a
few hundred Wh does not switch the inverter back and forth; and the end of
the cheap rate is asked of the tariff once per quarter hour.

Pure: the coordinator feeds the clock, the price view, the coming
daylights with their sun and the pack's room.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Dict, Optional, Sequence, cast

#: Once the pack is kept, the coming sun may outgrow its room by this share
#: of the capacity before the hold lets go.
DEAR_HOLD_BAND = 0.05

#: How long one answer to "when does the cheap rate end" is reused. The
#: answer only moves when that time passes or the tariff changes.
_RATE_END_MEMO = timedelta(minutes=15)

#: A daylight is asked for its rate in these steps.
_RATE_STEP = timedelta(minutes=30)


def sun_fits_pack(net_sun_kwh: Optional[float], room_kwh: Optional[float],
                  capacity_kwh: float, held: bool = False) -> Optional[bool]:
    """Does the coming daylight's sun, after the house, still fit into the
    pack as it stands? ``None``: no forecast, or no room to read.

    While the sun fits, a kept pack loses nothing and still holds its charge
    for the dear hour. ``held``: the hold stands, so the sun may outgrow the
    room by ``DEAR_HOLD_BAND``."""
    if net_sun_kwh is None or room_kwh is None:
        return None
    band = DEAR_HOLD_BAND * max(0.0, float(capacity_kwh or 0.0)) if held else 0.0
    return float(net_sun_kwh) <= max(0.0, float(room_kwh)) + band


@dataclass(frozen=True)
class Daylight:
    """One coming daylight: from when to when the sun is up, and its sun
    after the house's share in kWh (``None``: no forecast reaches it, or
    the estimate failed)."""
    start: datetime
    end: datetime
    net_kwh: Optional[float] = None


@dataclass(frozen=True)
class DearHold:
    """This cycle's facts for the hold through a one-price day.

    ``rate_cheap``: this hour is at the tariff's cheap rate. ``sun_fits``:
    the sun before the next dear hour fits into the pack (``None``: nobody
    can say). ``dear_from``: when the cheap rate ends.

    For the plan's battery walk, which asks each slot with the level it
    walked to (``build_night_ledger(keep_for_dear=…)``): ``night_sun_kwh``
    is the sun the pack must have room for through the coming night,
    ``later_sun_kwh`` the same for the night after it. ``None``: nobody can
    say, so that night is walked as before. ``night_fits``: the coming
    night's answer at the pack's level now, the word the plan's signature
    follows.

    The default is "nothing to keep": a tariff with one price, a dynamic
    tariff, both switches off."""
    rate_cheap: bool = False
    sun_fits: Optional[bool] = None
    dear_from: Optional[datetime] = None
    night_sun_kwh: Optional[float] = None
    later_sun_kwh: Optional[float] = None
    night_fits: Optional[bool] = None

    def verdict_inputs(self) -> Dict[str, Any]:
        """The keyword inputs ``sink_verdicts`` takes for this hold; ``{}``
        outside a cheap-rate hour, so the verdict is built as before."""
        if not self.rate_cheap:
            return {}
        return {"rate_cheap": True, "sun_fits": self.sun_fits,
                "dear_from": self.dear_from}


NOTHING = DearHold()


class DearHoldTracker:
    """Tracks ``DearHold`` across cycles. One per coordinator."""

    def __init__(self) -> None:
        self._held = False
        self._memo: Optional[tuple[Any, ...]] = None
        self._last: tuple[Any, ...] = (None, None)
        self._cheap_days: Dict[Any, tuple[Any, ...]] = {}

    def update(self, *, now: datetime, view: Any, enabled: bool,
               daylights: Sequence[Daylight], room_kwh: Optional[float],
               capacity_kwh: float) -> DearHold:
        """This cycle's value.

        ``view``: the house tariff's ``PriceView``. ``enabled``: a switch
        that keeps the pack in cheap hours is on. ``daylights``: the coming
        daylights in order, today's rest first while the sun is up.
        ``room_kwh``: what the pack can still take (``None``: its level was
        not read, and the last answer stands)."""
        if not enabled or view is None or not _has_rate_word(view):
            self._held, self._last = False, (None, None)
            return NOTHING
        rate_cheap = bool(view.rate_cheap_at(now))
        ahead = [d for d in daylights if d.end > now]
        # live: the next sun to arrive. The coming night: the daylight
        # after it, which by day is tomorrow's.
        nxt = ahead[0] if ahead else None
        after = [d for d in ahead if d.start > now]
        night_sun = self._counted(view, now, after[0] if after else None)
        later_sun = self._counted(view, now, after[1] if len(after) > 1 else None)
        if room_kwh is None:
            fits, night_fits = self._last
        else:
            fits = sun_fits_pack(self._counted(view, now, nxt), room_kwh,
                                 capacity_kwh, held=self._held and rate_cheap)
            night_fits = sun_fits_pack(night_sun, room_kwh, capacity_kwh,
                                       held=self._held and rate_cheap)
        self._last = (fits, night_fits)
        self._held = rate_cheap and fits is True
        return DearHold(
            rate_cheap=rate_cheap, sun_fits=fits,
            dear_from=self._rate_end(view, now) if rate_cheap else None,
            night_sun_kwh=night_sun, later_sun_kwh=later_sun,
            night_fits=night_fits)

    def _counted(self, view: Any, now: datetime,
                 day: Optional[Daylight]) -> Optional[float]:
        """The sun of ``day`` the pack must have room for. A daylight that
        is not at the cheap rate from end to end has a dear hour before or
        inside it: the wait is over by then, so its sun counts as none."""
        if day is None:
            return None
        if not self._cheap_throughout(view, now, day):
            return 0.0
        return day.net_kwh

    def _cheap_throughout(self, view: Any, now: datetime, day: Daylight) -> bool:
        key = (day.end, id(view.provider))
        memo = self._cheap_days.get(key)
        # the provider itself is kept and compared: an id can be reused
        if memo is not None and memo[0] > now and memo[2] is view.provider:
            return cast(bool, memo[1])
        cheap, t = True, max(day.start, now)
        try:
            while cheap and t < day.end:
                cheap = bool(view.rate_cheap_at(t))
                t += _RATE_STEP
            cheap = cheap and bool(view.rate_cheap_at(day.end))
        except Exception:  # noqa: BLE001 — a tariff that cannot say: the sun counts
            cheap = True
        self._cheap_days = {k: v for k, v in self._cheap_days.items()
                            if v[0] > now}
        self._cheap_days[key] = (now + _RATE_END_MEMO, cheap, view.provider)
        return cheap

    def _rate_end(self, view: Any, now: datetime) -> Optional[datetime]:
        memo = self._memo
        if (memo is not None and memo[0] > now and memo[1] is view.provider
                and (memo[2] is None or memo[2] > now)):
            return cast("Optional[datetime]", memo[2])
        try:
            at = view.dear_rate_from(now)
        except Exception:  # noqa: BLE001 — no answer names no hour
            at = None
        self._memo = (now + _RATE_END_MEMO, view.provider, at)
        return cast("Optional[datetime]", at)


def _has_rate_word(view: Any) -> bool:
    """A tariff that names a cheap RATE of its own: two rates, or a
    calendar. One price has none; a dynamic tariff's level already compares
    the hours it knows."""
    try:
        return view.rate_cheap_fn() is not None and view.has_cheap_rate()
    except Exception:  # noqa: BLE001 — a tariff that cannot say has none
        return False
