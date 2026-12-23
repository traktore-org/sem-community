"""(#1509) A car's last read level, kept over a restart — when the plug-in is
the same one.

``EVTaperDetector`` knows this plug-in's last real level and what was charged
since (#708). Both lived in memory only: after a restart a sleeping car had
no level, so its need was the whole pack, and a car that says its old level
again was charged past its target by everything delivered before the restart.

The saved level is dangerous when it is not this plug-in's: a car that was
driven meanwhile would be charged too little. So it is used only when a plug
sensor says a car is there, and

* the plug sensor has not changed since the save (Home Assistant kept
  running: a reload). That proves it; or
* nobody watched the plug for at most ``UNWATCHED_MAX_S``. A restart starts
  every ``last_changed`` anew, so time is all there is;

and nothing speaks against it: the charger's session counter went back (a new
session), its lifetime counter rose by more than its session counter (another
session in between), more was counted than the box can deliver, or the car,
or a sensor these come from, was exchanged in the settings. Any doubt: no
remembered level, as before.

Accepted: a car swapped or driven within those 15 minutes, while Home
Assistant is down and nothing was charging, looks like the same plug-in. The
next reading corrects it.

The record on disk must not outlive its plug-in either: a crash would bring
it back. So an unplug, a plug-in and a record that was refused are written at
once (``SEMCoordinator._write_level_events``), not with the next regular save.

Pure: no Home Assistant. Only measured quantities; the virtual estimate is
no input (#440/#446).
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Optional

#: The longest gap in which nobody watched the plug. Long enough for a
#: restart, an update and a store written up to five minutes before a crash;
#: a trip this short costs a car a few kWh at most, and a car that was just
#: driven is awake and says its level itself.
UNWATCHED_MAX_S = 900.0
#: counter noise, as in ``session_energy.RESET_DROP_KWH``
_DROP_KWH = 0.01
#: how far the two counters may differ (their update times and steps)
_DISAGREE_KWH = 0.5


@dataclass(frozen=True)
class PlugFacts:
    """What one charger's own sensors say this cycle."""

    #: a car is there (the cycle's confirmed answer); None: cannot be asked
    connected: Optional[bool]
    #: since when the plug sensor itself says "on"; None when it does not
    plugged_since: Optional[datetime]
    session_kwh: Optional[float]
    lifetime_kwh: Optional[float]
    #: the entities behind the level, the plug and the two counters
    sources: tuple[Optional[str], ...]


@dataclass
class SavedLevel:
    """The last real level of a plug-in, as it was saved."""

    level: float
    #: AC-side kWh delivered since that reading, up to the save
    kwh_since: float
    saved_at: datetime
    session_kwh: Optional[float]
    lifetime_kwh: Optional[float]
    sources: tuple[Optional[str], ...]
    #: after the restart: when the plug sensor first said a car is there
    seen_at: Optional[datetime] = None

    def as_state(self) -> dict[str, Any]:
        return {
            "level": self.level,
            "kwh_since": round(self.kwh_since, 3),
            "saved_at": self.saved_at.isoformat(),
            "session_kwh": self.session_kwh,
            "lifetime_kwh": self.lifetime_kwh,
            "sources": list(self.sources),
        }

    @classmethod
    def from_state(cls, raw: Any) -> Optional["SavedLevel"]:
        """None for an older store or anything that does not read right."""
        if not isinstance(raw, dict):
            return None
        try:
            level = float(raw["level"])
            since = float(raw["kwh_since"])
            saved_at = datetime.fromisoformat(str(raw["saved_at"]))
            counters = [None if raw.get(k) is None else float(raw[k])
                        for k in ("session_kwh", "lifetime_kwh")]
            sources = tuple(None if s is None else str(s) for s in raw["sources"])
        except (KeyError, TypeError, ValueError):
            return None
        numbers = [level, since, *(c for c in counters if c is not None)]
        if (not all(math.isfinite(n) for n in numbers) or since < 0
                or not 0 <= level <= 100 or saved_at.tzinfo is None):
            return None
        return cls(level, since, saved_at, counters[0], counters[1], sources)


@dataclass(frozen=True)
class Verdict:
    """``same``: True, False, or None — cannot tell yet, ask again."""

    same: Optional[bool]
    why: str
    #: kWh the charger counted since the save (0 with no counter)
    counted_kwh: float = 0.0


def judge(saved: SavedLevel, facts: PlugFacts, now: datetime,
          max_kw: float) -> Verdict:
    """Is this plug-in the one ``saved`` belongs to? See the module text."""
    if facts.sources != saved.sources:
        return Verdict(False, "the car or a sensor was exchanged in the settings")
    if facts.connected is None:
        return Verdict(None, "the plug sensor does not answer yet")
    if not facts.connected:
        return Verdict(False, "the car was unplugged")
    if saved.seen_at is None:
        saved.seen_at = now
    unwatched_s = (saved.seen_at - saved.saved_at).total_seconds()
    unbroken = (facts.plugged_since is not None
                and facts.plugged_since <= saved.saved_at)
    if unwatched_s < 0:
        return Verdict(False, "the clock went back")
    if not unbroken and unwatched_s > UNWATCHED_MAX_S:
        return Verdict(False, f"nobody watched the plug for {unwatched_s / 60:.0f} min")

    rises: list[float] = []
    for before, after, name in (
            (saved.session_kwh, facts.session_kwh, "session"),
            (saved.lifetime_kwh, facts.lifetime_kwh, "lifetime")):
        if before is None:
            continue
        if after is None:
            return Verdict(None, f"the {name} counter does not answer yet")
        if after < before - _DROP_KWH:
            return Verdict(False, f"the {name} counter started again")
        rises.append(max(0.0, after - before))
    if len(rises) == 2 and rises[1] > rises[0] + _DISAGREE_KWH:
        return Verdict(False, "another session ran in between")
    counted = min(rises, default=0.0)
    hours = (now - saved.saved_at).total_seconds() / 3600.0
    if counted > max_kw * 1.1 * hours + _DISAGREE_KWH:
        return Verdict(False, "more was counted than the charger can deliver")
    return Verdict(True, "the plug never opened" if unbroken
                   else "a short gap, nothing speaks against it", counted)
