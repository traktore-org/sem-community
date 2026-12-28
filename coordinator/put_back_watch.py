"""(#1362) A put-back is done when the device does it, not when it shows it.

Execution layer. SEM sets a mode on an inverter (a select) to hold the
battery and puts the old option back after. Until 28.12.2026 the put-back
ended on a READ: the select shows the old option for a while, so it is back.

A select that belongs to a cloud shows what was written to it. The cloud took
SEM's put-back and showed it; the inverter's logger was offline and never got
it. SEM dropped its record, said nothing, and the house stayed on the grid
(@matekogon, 28.12.2026, the fourth report of this act in two weeks).

The rule here is the one the charger's reconciler has: compare what SEM
wants with what the device DOES. After a put-back the battery must give the
house power again. Home Assistant measures that; SEM only asks:

- ``True``: a pack gives the house power. The put-back is done.
- ``False``: the pack sends nothing while the house buys from the grid with
  no sun, and it is not empty. After ``EFFECT_MISSING_S`` the put-back goes
  out again, although the select shows it; each next one waits twice as
  long for the battery (5, 10, 20, 40 minutes).
- ``None``: could not ask (no reading, sun, an empty pack, no load). Nothing
  is concluded from it (#925).

SEM writes only on that "no". A select that shows SEM's own option again
is the same unfinished put-back when the battery is needed and gives
nothing: it goes out again at once. While nothing can be asked, a read
alone sends nothing, so a mode the user sets by hand in the sun is left.

Bounded: ``MAX_SENDS`` writes over 75 minutes. After that it is LEFT: the
story stands (a Repair) and one write an hour still goes out, on the same
evidence, for the first ``WATCH_MAX_S``, so a cloud that works again in the
afternoon gives the battery back without the user. A watch ends when the
battery gives power, when the select shows a third option (the user's), or
by age: one day, two when it is left.

Pure: no Home Assistant, no clock of its own. The caller gives the reads
and the time and does the write. One watch per entity, kept by the caller's
record so a restart goes on with it. Written for any setting SEM gives back;
the hold select is its first user.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Optional

#: a pack that sends nothing this long while the house buys is not back
EFFECT_MISSING_S = 5 * 60.0
#: put-backs the watch may send; then it is left, and said
MAX_SENDS = 4
#: once left: one write per this long, for the first ``WATCH_MAX_S``
SLOW_WAIT_S = 3600.0
#: a watch older than this ends when nothing could be asked for a day; a
#: left one stops writing
WATCH_MAX_S = 24 * 3600.0
#: a pack below this level may send nothing for its own reasons (the
#: inverter's cut-off): its silence is "could not ask", not "not back"
EFFECT_MIN_SOC = 30.0
#: a pack gives the house power from here (below 0 is discharge)
GIVES_W = 100.0
#: events kept per record for the diagnostics
EVENTS_KEPT = 40


class Step(Enum):
    """What the caller does this cycle."""
    KEEP = "keep"       # nothing: wait, or could not ask
    SEND = "send"       # write ``back`` again
    DONE = "done"       # drop the watch
    LEFT = "left"       # nothing more is written; the story stands


@dataclass
class Watch:
    """One put-back that the read rule took as done."""
    sem_value: str                      # the option SEM had set
    back: str                           # the option SEM put back
    since: float                        # epoch seconds
    sent: int = 0                       # put-backs the watch sent
    left: bool = False                  # the sends are used up
    #: this lifetime only (monotonic seconds)
    last_sent: Optional[float] = field(default=None, compare=False)
    missing_since: Optional[float] = field(default=None, compare=False)

    def row(self) -> list[Any]:
        """What a restart needs."""
        return [self.sem_value, self.back, float(self.since), int(self.sent),
                bool(self.left)]

    @classmethod
    def from_row(cls, row: Any) -> "Optional[Watch]":
        try:
            if (not isinstance(row, list) or len(row) != 5
                    or not all(isinstance(x, str) and x for x in row[:2])
                    or row[0] == row[1]
                    or isinstance(row[2], bool)
                    or not isinstance(row[2], (int, float))
                    or not 0 < float(row[2]) < 1e11       # a time, in seconds
                    or isinstance(row[3], bool) or not isinstance(row[3], int)
                    or not 0 <= row[3] <= 1000
                    or not isinstance(row[4], bool)):
                return None
            return cls(row[0], row[1], float(row[2]), int(row[3]), bool(row[4]))
        except (OverflowError, ValueError, TypeError):
            return None                         # a number no clock gives


def effect_of(pack_w: Optional[float], idle_soc: Optional[float]) -> Optional[bool]:
    """Does the battery give the house power? ``pack_w`` is the pack's power
    this cycle (below 0 is discharge), ``idle_soc`` its level when it sent
    nothing while the house bought from the grid with no sun, else None
    (both from ``decide_battery``, which reads them). Yes, no, or could not
    ask."""
    if pack_w is not None and pack_w == pack_w and pack_w <= -GIVES_W:
        return True
    if (idle_soc is not None and idle_soc == idle_soc
            and idle_soc >= EFFECT_MIN_SOC):
        return False
    return None


def wait_s(sent: int) -> float:
    """The wait for the battery before send number ``sent + 1``: 5, 10, 20,
    40 minutes."""
    return float(EFFECT_MISSING_S * 2 ** min(max(0, sent), MAX_SENDS - 1))


def step(watch: Watch, shown: Optional[str], effect: Optional[bool],
         now: float, epoch: float) -> tuple[Step, Optional[str]]:
    """One cycle of a watch. ``shown`` is the select's read (None: it cannot
    be read), ``now`` monotonic seconds, ``epoch`` wall seconds. Returns the
    step and, when the put-back is not done, why. Moves ``watch``'s counts;
    the caller writes on ``SEND`` and then calls :func:`sent`.

    SEM writes only on evidence: the battery is needed and gives nothing
    (``effect`` is False). A read alone never sends anything, so a mode the
    user sets by hand while the battery is not needed is left alone."""
    age = epoch - watch.since
    again = shown == watch.sem_value
    story = (f"shows '{watch.sem_value}' again after SEM put back "
             f"'{watch.back}'" if again else
             f"shows '{watch.back}' but the battery gives the house nothing")
    if watch.left:
        said: Optional[str] = (f"{story} — SEM sent '{watch.back}' "
                               f"{watch.sent} times; set it by hand")
    elif watch.sent:
        said = (f"{story} — SEM sent '{watch.back}' again ({watch.sent}x) "
                "and waits for the battery")
    else:
        said = None
    quiet = Step.LEFT if watch.left else Step.KEEP
    # by age first, whatever the reads say; a time from a clock that was
    # ahead ends it too
    if age > (2 if watch.left else 1) * WATCH_MAX_S or age < -3600.0:
        return Step.DONE, None
    if shown is None:
        return quiet, said                      # could not ask the select
    if shown not in (watch.sem_value, watch.back):
        return Step.DONE, None                  # a third option: the user's
    if effect is True:
        return Step.DONE, None                  # the battery gives: back
    if effect is None:
        watch.missing_since = None              # the five minutes start again
        return quiet, said
    if watch.missing_since is None:
        watch.missing_since = now
    if watch.left:
        if watch.last_sent is None:
            watch.last_sent = now               # a restart sends nothing at once
        if age <= WATCH_MAX_S and now - watch.last_sent >= SLOW_WAIT_S:
            return Step.SEND, said              # once an hour, for a day
        return Step.LEFT, said
    if watch.sent >= MAX_SENDS:
        watch.left = True
        return Step.LEFT, (f"{story} — SEM sent '{watch.back}' {watch.sent} "
                           "times; set it by hand")
    since = watch.last_sent if watch.last_sent is not None else watch.missing_since
    if not (again and not watch.sent) and now - since < wait_s(watch.sent):
        return Step.KEEP, said
    return Step.SEND, f"{story} — SEM sends '{watch.back}' again"


def sent(watch: Watch, now: float) -> None:
    """A put-back of the watch went out (taken or not: both count, a cloud
    is not asked more often because it said no)."""
    watch.sent += 1
    watch.last_sent = now


class Events:
    """The last writes and what followed, for the diagnostics. A report of
    "it did not switch" could not be read from the file before: the record
    was empty and nothing said what SEM had sent."""

    def __init__(self) -> None:
        self._rows: deque[dict[str, Any]] = deque(maxlen=EVENTS_KEPT)

    def add(self, when: str, entity: str, what: str, value: Any = None,
            result: Any = None) -> None:
        row: dict[str, Any] = {"at": when, "entity": entity, "what": what}
        if value is not None:
            row["value"] = str(value)
        if result is not None:
            row["result"] = str(result)
        self._rows.append(row)

    def snapshot(self) -> list[dict[str, Any]]:
        return list(self._rows)
