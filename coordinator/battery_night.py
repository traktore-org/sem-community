"""#800 — the battery's night, written down.

The #755 learner answers demand-size questions; #778's budget question
("how much may tonight spend") needs the battery's night as a SUPPLY
story. Three series, none recorded anywhere before this module:

* **Overnight drain** — flow-attributed (``battery_to_home`` only). A SOC
  delta would conflate house drain with evening EV assist and export,
  poisoning the series the moment the assist feature this feeds ever
  runs. Assist and export are recorded beside it for attribution, and so
  is the night's charge (#1045): the capacity reader divides energy by a
  SOC span, and that span counts all of them.
* **Morning refill** — when the pack first reached full, against the
  dampened forecast's promise captured at day start.
* **Clipping hours** — SOC full while export runs: the only possible
  evidence for "more could have been spent last night for free".

Design rules inherited from the learner (#755), adapted where the
direction flips:

* Silence is not a measurement — but a blip is not silence: modbus rigs
  drop the battery sensor for 40-90 s every few minutes (807 s across
  one observed .175 evening), and zero-counting those both loses real
  drain and prices gap, refusing every rig night forever. An unmeasured
  streak up to ``MAX_SAMPLE_GAP_S`` is bridged with the LAST measured
  flows and reported as ``held_s``; anything longer, and any sampling
  hole (a restart), accumulates ``gap_s`` and refuses the night
  (``trainable=False``) — never integrated across.
* Censoring is explicit and here it points DOWN: a night where the
  battery hit reserve and the grid took over observes LESS drain than
  the house needed (``reserve_hit`` — the budget's consumer must treat
  such drains as floors, the mirror of the demand learner's ceilings).
* Covariates are stamped, not modeled: date and outdoor temperature ride
  the record so a heating-season bucketing is POSSIBLE later; building
  buckets waits for real records (the pillar rule).

Recording only — the budget consumer is #778 (2.1). Pure: values in,
values out. No clock, no I/O, no Home Assistant.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, replace
from datetime import date
from typing import Any, Dict, List, Optional, Tuple

from .charge_end import END_MARGIN, END_MIN_SOC, charge_end_level
from .measured_capacity import MIN_SAMPLES, capacity_progress

# A sampling hole longer than this is a gap: nothing is integrated
# across it and the night is refused. Mirrors demand_outcome's guard.
MAX_SAMPLE_GAP_S = 300.0

# "Full" for refill/clipping purposes. 99.5 would miss BMS balancing
# plateaus that sit at 99.x for hours while the pack is, for every
# practical purpose, full and clipping.
FULL_SOC = 99.0

# Export above this counts as clipping while the pack is full — below it
# is metering noise around zero.
CLIP_EXPORT_W = 50.0

#: (#1600) A pack at its own level that moves no more than this either way
#: is not charging: the same watts Force charge's stall reads (#1164,
#: ``decide_battery.MANUAL_CHARGE_STALL_W``).
FULL_IDLE_W = 100.0

#: (#1578) How long the battery size's count waits for the level sensor to
#: catch up with the power sensor, either way: the gap limit above.
MOVING_GRACE_S = MAX_SAMPLE_GAP_S

#: (#1578) …and after that, until the level's first step, at most this long:
#: a level that reaches SEM later still brings the run's own fall.
LATE_STEP_S = 3 * MAX_SAMPLE_GAP_S

#: (#1600) …for this long, as the stall waits (``MANUAL_CHARGE_STALL_S``):
#: the grid meter and the battery sensor update at different speeds, so one
#: sample of "idle while power goes out" is no proof.
FULL_DWELL_S = 15 * 60.0


def _finite_or_none(value: Any) -> Optional[float]:
    """A stored number, or None when the store holds none (or no number)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) else None


def full_soc_of(end_soc: Any) -> float:
    """(#1600) The level at which one pack may count as full.

    ``end_soc`` is the pack's own end-of-charge level (the entity the user
    picked, #1166), or ``None``. With a level: ``END_MARGIN`` under it, as
    Force charge's stall counts, and never above ``FULL_SOC``. Without one,
    or with a reading that is no level (``charge_end_level``): ``FULL_SOC``,
    as before. Under ``FULL_SOC`` a pack is full only as ``at_own_full``
    says."""
    end = charge_end_level(end_soc)
    if end is None:
        return FULL_SOC
    return min(FULL_SOC, end - END_MARGIN)


def _levels(pack_levels: Any) -> List[Tuple[Optional[float], float]]:
    """``(soc or None, full)`` pairs; anything else is dropped."""
    out: List[Tuple[Optional[float], float]] = []
    for item in pack_levels or ():
        try:
            soc, full = item
            out.append((None if soc is None else float(soc), float(full)))
        except (TypeError, ValueError):
            continue
    return out


def _shown_levels(stored: Any) -> Dict[int, float]:
    """(#1601) The stored levels the packs have shown they stop at. A store
    from before, or a damaged entry: none (the room counts to 100 %)."""
    out: Dict[int, float] = {}
    if not isinstance(stored, dict):
        return out
    for key, value in stored.items():
        try:
            if isinstance(value, bool):
                continue
            i, full = int(key), float(value)
        except (TypeError, ValueError):
            continue
        if (i >= 0 and math.isfinite(full)
                and END_MIN_SOC - END_MARGIN <= full < FULL_SOC):
            out[i] = full
    return out


def at_own_level(pack_levels: Any) -> bool:
    """(#1600) Is every pack at or above its own full level, with at least
    one of those levels under ``FULL_SOC``? ``pack_levels`` holds ``(soc,
    full)`` per pack; a pack with no level read is not at it. Each pack on
    its own: a pack above its low level must not hide one below its own."""
    levels = _levels(pack_levels)
    return (bool(levels) and any(full < FULL_SOC for _soc, full in levels)
            and all(soc is not None and soc >= full for soc, full in levels))


def past_own_level(pack_levels: Any) -> bool:
    """(#1600) Has a pack gone more than ``END_MARGIN`` above its own end of
    charge? Then that level is not where the pack stops: the role may hold
    a level where only a GRID charge stops (a grid charge cutoff),
    and the sun fills the pack past it."""
    return any(soc is not None and full < FULL_SOC
               and soc > full + 2 * END_MARGIN
               for soc, full in _levels(pack_levels))


def at_own_full(soc: Any, pack_levels: Any, *, moves_w: Any,
                export_w: Any) -> bool:
    """(#1600) Does this sample show the packs stopped at their own level?

    A pack its inverter stops at 80 % never reached 99 %, so a day that
    filled it ended "the promised refill never came". The level counts only
    when the packs show they stopped there: the total ``soc`` is under
    ``FULL_SOC`` (at 99 % the old rule speaks), every pack is at its own
    level (``at_own_level``), no pack moves more than ``FULL_IDLE_W`` either
    way (``moves_w``, the most any one pack moves; ``None``: unknown), and
    more than ``CLIP_EXPORT_W`` goes to the grid. A pack that still takes
    charge would take that power first; one that sends power out is not
    idle (a sale, a pack covering the house). The tracker asks this for
    ``FULL_DWELL_S`` before it believes it."""
    try:
        return (moves_w is not None and not isinstance(moves_w, bool)
                and soc is not None and float(soc) < FULL_SOC
                and at_own_level(pack_levels)
                and abs(float(moves_w)) <= FULL_IDLE_W
                and float(export_w or 0.0) > CLIP_EXPORT_W)
    except (TypeError, ValueError):
        return False


# Reserve slack: SOC within this of the configured reserve counts as
# having reached the floor (SOC sensors step in whole percent).
RESERVE_EPS = 1.0

DEFAULT_MAX_NIGHTS = 60

#: (#1540) How old a night may be and still count for the battery's size once
#: it is past ``DEFAULT_MAX_NIGHTS``: long enough for one winter, in which no
#: night may use enough of the battery to measure it.
MAX_CAPACITY_NIGHT_AGE_DAYS = 180


def _day(record: Dict[str, Any]) -> Optional[date]:
    try:
        return date.fromisoformat(str(record.get("date")))
    except ValueError:
        return None

# (#800) Fastest discharge a bridge will believe, as a fraction of the pack per
# hour. A 1C pack empties in an hour; anything faster across a hole is a sensor
# re-initialising after a reboot, not a real discharge.
BRIDGE_MAX_C_RATE = 1.0

# (#800 round 3b) Holes up to this total stay trainable. The first live
# night's deploy restart priced ~110 s of sensor warm-up as gap — honest —
# but zero tolerance would have refused a 10-hour night over it, and with
# a daily automated restart on the rig, every night forever. One or two
# fast restarts pass; a real outage refuses. gap_s stays on the record
# regardless, so a consumer may always be stricter.
GAP_TOLERANCE_S = 300.0


@dataclass
class Sample:
    """One cycle's readings, flows in watts."""
    battery_to_home_w: float = 0.0
    battery_to_ev_w: float = 0.0
    battery_to_grid_w: float = 0.0
    # (#778 spec) The house's overnight NEED is drain + what the grid
    # supplied meanwhile — battery_to_home alone under-observes it on any
    # night the battery sat at reserve or a mode kept it out of the loop.
    grid_to_home_w: float = 0.0
    # Day-phase house consumption — lets 2.1 decompose a missed refill
    # promise into PV-wrong vs consumption-wrong.
    home_w: float = 0.0
    # (#778) The pack's own discharge POWER this cycle, if the install
    # publishes it. Not integrated — only used to check that the attributed
    # flows above fit inside it, per sample. Energy counters cannot be used
    # here: the daily one resets at midnight while a night does not, so
    # comparing them condemned ordinary nights. See flow_invariant.
    battery_discharge_w: Optional[float] = None
    # (#1045) The pack's own charge power. The SOC span is net of any charge
    # taken in the same night, so the capacity reader needs it to compare
    # like with like.
    battery_charge_w: float = 0.0
    soc: Optional[float] = None
    soc_available: bool = True
    export_w: float = 0.0
    measured: bool = True
    # (#1600) The most any one pack moves this cycle, either way, in W; None
    # when one pack's power is no reading. The fleet's charge power cannot
    # say it: it is 0 W for a discharging pack, and two packs can cancel out.
    pack_moves_w: Optional[float] = None
    # (#1600) ``(soc or None, full)`` for each pack: its level and the level
    # it counts full at (``full_soc_of`` of its own end of charge).
    pack_levels: Tuple[Tuple[Optional[float], float], ...] = ()
    # (#1601) SEM itself forces the pack to charge or discharge this cycle.
    # A Force charge ends at the same end-of-charge level, so a pack that
    # stops there under it shows nothing about where the SUN stops it.
    commanded: bool = False


class BatteryNightTracker:
    """Night → day → seal-at-next-night state machine.

    One record spans night N and the FOLLOWING day, because the refill
    and the clipping ARE the day's answer to the night's question. It
    seals when the next night begins.
    """

    def __init__(self, reserve_soc: float,
                 max_nights: int = DEFAULT_MAX_NIGHTS,
                 capacity_kwh: Optional[float] = None) -> None:
        self.reserve_soc = float(reserve_soc)
        self.max_nights = int(max_nights)
        # (#800) Needed to convert SOC points into kWh when bridging a
        # sampling hole. None disables the bridge rather than guessing a pack
        # size — a fabricated capacity would fabricate the very number the
        # #778 envelope is built from.
        self.capacity_kwh = (None if capacity_kwh is None
                             else float(capacity_kwh))
        self._sealed: List[Dict[str, Any]] = []
        #: (#1540) nights past ``max_nights`` that measured the battery's size
        self._capacity_nights: List[Dict[str, Any]] = []
        #: (#1601) Per pack, by its place: the full level (``full_soc_of``)
        #: the pack has shown it stops at (the packs sat there for
        #: ``FULL_DWELL_S``, ``own_full_now``). Kept across nights and
        #: restarts; a pack that goes past it loses it. ``shown_top`` reads it.
        self._shown_full: Dict[int, float] = {}
        self._reset()

    def _reset(self) -> None:
        self._phase = "idle"           # idle / night / day
        self._date: Optional[str] = None
        self._last_ts: Optional[float] = None
        self._drain_j = 0.0            # watt-seconds
        # (#778) False once any night sample showed more energy leaving the
        # (#800) Energy recovered across sampling holes from the pack's own
        # SOC, and how much wall time those holes covered.
        self._bridged_j = 0.0
        self._bridged_s = 0.0
        self._bridge_failed = False
        # (#778) How long the attributed flows exceeded the pack's discharge.
        # A duration, not a latch: one sample of sensor skew is thirty seconds
        # of a ten-hour night and must not condemn it.
        self._flow_violation_s = 0.0
        self._assist_j = 0.0
        self._export_j = 0.0
        self._charge_j = 0.0
        # (#1045) False for a night restored from a store written before the
        # charge was counted: what went in before the restart is unknown, and
        # the record says so rather than claiming 0.
        self._charge_known = True
        # (#1578) The battery's size counts only the cycles in which the pack
        # moves more than ``FULL_IDLE_W``: its level fall (percent), what
        # left it and what went in. At rest a pack's own use lowers the
        # level while nothing reaches the house (one pack read +15 W
        # in while its counter counted 24 W out). Counted in, the night's
        # rest hours made a 10 kWh pack read 5 kWh.
        self._moving_soc = 0.0
        self._moving_out_j = 0.0
        self._moving_in_j = 0.0
        self._last_soc: Optional[float] = None
        #: when the pack last moved, and the level fall seen at rest since
        #: (time, points) within ``MOVING_GRACE_S``: the two sensors may lag
        self._moving_at: Optional[float] = None
        self._rest_fall: List[Tuple[float, float, float, float]] = []
        #: after a run, still waiting for the level's first step
        self._late_open = False
        #: since the last level reading: moving / rest / mixed, and the
        #: energy out and in of its moving cycles (a restart starts anew)
        self._span_kind: Optional[str] = None
        self._span_out_j = 0.0
        self._span_in_j = 0.0
        # False for a night restored from a store written before this
        self._moving_known = True
        self._gap_s = 0.0
        # (#837) The night's OWN gap/hold, frozen at dawn. gap_s and held_s
        # keep accumulating through the day phase — they have to, the day is
        # measured too — but a record does not seal until the NEXT night
        # opens, so reading the running totals made every night carry the
        # following day's sensor dropouts as if they were its own. On .175
        # that meant ~2,750 s of DAYTIME modbus flakiness refusing nights it
        # never touched, and #778 sat at 1 usable night of 5 indefinitely.
        # None until dawn: a record sealed straight out of the night phase
        # (a restart mid-night) still reports the live totals.
        self._night_gap_s: Optional[float] = None
        self._night_held_s: Optional[float] = None
        self._reserve_hit = False
        self._soc_start: Optional[float] = None
        self._soc_morning: Optional[float] = None
        self._soc_seen = False
        self._temp_c: Optional[float] = None
        self._forecast_kwh: Optional[float] = None
        # (#1599) Could the morning's forecast fill the pack? None: unknown.
        self._refill_promised: Optional[bool] = None
        self._refill_full_at: Optional[float] = None
        # (#1600) Full at the packs' own level: since when the samples show
        # it, whether that has held ``FULL_DWELL_S`` (``own_full_now``), and
        # the clipping seen while waiting. Not persisted: a restart waits
        # again, the latched ``refill_full_at`` stays.
        self._own_full_since: Optional[float] = None
        self.own_full_now = False
        self._own_clip_pending_s = 0.0
        # (#1601) SEM forced the pack during this wait: it shows no level
        self._own_commanded = False
        # (#1600) What the own level gave, so it can be taken back when a
        # pack goes past its level later that day (``past_own_level``).
        self._full_by_own = False
        self._own_clipped_s = 0.0
        self._own_disproved = False
        self._clipped_s = 0.0
        self._night_grid_j = 0.0
        self._day_home_j = 0.0
        self._held_s = 0.0
        # Hold state — deliberately NOT persisted: a new process has no
        # last measured flows, so a restart's warm-up prices as gap and
        # the hold can never bridge an outage it did not observe.
        self._unmeasured_streak_s = 0.0
        self._last_good: Optional[Sample] = None

    # ── lifecycle ────────────────────────────────────────────────

    def start(self, night_date: str,
              outdoor_temp_c: Optional[float]) -> None:
        """Open a night. An open record that never reached its seal is
        dropped — a half night teaches nothing safely."""
        self._reset()
        self._phase = "night"
        self._date = str(night_date)
        self._temp_c = outdoor_temp_c

    def set_forecast_kwh(self, kwh: Optional[float],
                         refill_sun_kwh: Optional[float] = None) -> None:
        """The dampened forecast's promise for the refill day — first
        call wins; a later restatement is a different claim than the one
        the morning should be judged against (#755 pillar 2's rule).

        (#1599) ``refill_sun_kwh`` is the sun the rest of the day can put in
        the pack: the dampened forecast left, less the house's expected draw
        until sunset. The refill is promised only when it covers the room
        the pack had at dawn. Before, any forecast was a promise, so a winter
        day too dull to fill anything ended "the promised refill never came".
        """
        if self._forecast_kwh is None and kwh is not None:
            self._forecast_kwh = float(kwh)
            self._refill_promised = self._promise(refill_sun_kwh)

    def _promise(self, refill_sun_kwh: Optional[float]) -> Optional[bool]:
        """(#1599) Does this much sun fill the pack from its dawn level?
        None when the sun, the pack's size or its dawn level is unknown."""
        cap, soc = self.capacity_kwh, self._soc_morning
        if refill_sun_kwh is None or cap is None or cap <= 0 or soc is None:
            return None
        # (#1600) Room to 99 % even for a pack with its own lower level: that
        # level may stop only a grid charge, and a promise too easy to make
        # would say "never came" about a pack still filling from the sun.
        room = cap * max(0.0, FULL_SOC - float(soc)) / 100.0
        return float(refill_sun_kwh) >= room

    def tick(self, now: float, in_night: bool, s: Sample) -> None:
        if self._phase == "idle":
            return
        dt = 0.0
        if self._last_ts is not None:
            dt = max(0.0, now - self._last_ts)
        self._last_ts = now

        # (#1600) This sample's watts: measured, held, or dark.
        flows = "measured" if s.measured else "dark"
        if dt > MAX_SAMPLE_GAP_S:
            # A restart is a hole in the SAMPLING, not in the physics: the
            # pack's SOC kept counting the whole time, so ask the pack what
            # happened rather than writing the interval off. Without this a
            # reboot silently UNDER-states the drain — and users reboot.
            self._bridge_hole(dt, s, in_night)
            self._gap_s += dt
            dt = 0.0                    # never integrate across a hole
            self._last_good = None      # …and never hold across one
            self._unmeasured_streak_s = 0.0
            self._own_full_off()        # (#1600) nor wait across one
        if not s.measured:
            if (self._last_good is not None
                    and self._unmeasured_streak_s + dt <= MAX_SAMPLE_GAP_S):
                # Zero-order hold: a short blip's flows read 0, which is
                # a lie — bridge with the last measured flows. SOC keeps
                # its own sensor's word (its availability is separate).
                self._unmeasured_streak_s += dt
                self._held_s += dt
                s = replace(self._last_good, soc=s.soc,
                            soc_available=s.soc_available, measured=False,
                            pack_levels=s.pack_levels, commanded=s.commanded)
                flows = "held"
            else:
                self._gap_s += dt
                dt = 0.0
        else:
            self._unmeasured_streak_s = 0.0
            self._last_good = s
        # (#1601) a pack past its level has not stopped there, night or day
        self._drop_passed_levels(s.pack_levels)

        if self._phase == "night":
            if not in_night:
                # Morning: freeze the night half, open the day half. The
                # flip tick's SOC belongs to the DAY — the night's morning
                # value is whatever its own last tick recorded.
                #
                # (#837) Freeze the night's gap/hold here too, for the same
                # reason and at the same instant. Everything the day spends
                # unmeasured is the day's business; the trainable gate is a
                # claim about the night.
                self._night_gap_s = self._gap_s
                self._night_held_s = self._held_s
                self._phase = "day"
                return
            if s.soc_available and s.soc is not None:
                self._soc_seen = True
            if s.battery_discharge_w is not None and dt > 0:
                from .flow_invariant import flows_balance
                if not flows_balance(
                        discharge_w=s.battery_discharge_w,
                        to_home=s.battery_to_home_w,
                        to_ev=s.battery_to_ev_w,
                        to_grid=s.battery_to_grid_w):
                    self._flow_violation_s += dt
            if dt > 0:
                self._drain_j += s.battery_to_home_w * dt
                self._assist_j += s.battery_to_ev_w * dt
                self._export_j += s.battery_to_grid_w * dt
                self._charge_j += s.battery_charge_w * dt
                self._night_grid_j += s.grid_to_home_w * dt
            self._moving_step(now, dt, s, flows)
            if s.soc_available and s.soc is not None:
                if self._soc_start is None:
                    self._soc_start = float(s.soc)
                self._soc_morning = float(s.soc)
                if s.soc <= self.reserve_soc + RESERVE_EPS:
                    self._reserve_hit = True
            return

        # ── day phase ──
        if in_night:
            self._sealed.append(self._record())
            self._prune()
            self._reset()
            return
        if dt > 0:
            self._day_home_j += s.home_w * dt
        # (#1600) full at 99 %, or at the packs' own level once they have
        # shown for ``FULL_DWELL_S`` that they stopped there
        self._own_full_step(now, dt, s, flows)
        if s.soc_available and s.soc is not None and (
                s.soc >= FULL_SOC or self.own_full_now):
            by_own = s.soc < FULL_SOC
            if self._refill_full_at is None:
                since = self._own_full_since if by_own else None
                self._refill_full_at = (now if since is None
                                        else min(now, since))
                self._full_by_own = by_own
            if dt > 0 and s.export_w > CLIP_EXPORT_W:
                self._clipped_s += dt
                if by_own:
                    self._own_clipped_s += dt

    def _moving_step(self, now: float, dt: float, s: "Sample",
                     flows: str) -> None:
        """(#1578) One night cycle of the battery size's own count.

        The level changes between two readings of it, so the count goes by
        those stretches. A stretch in which every cycle had measured watts
        and the pack moved more than ``FULL_IDLE_W`` either way counts its
        level fall and its energy out and in, together. A stretch in which
        it rested counts neither. A stretch with held or dark watts, a hole,
        or both moving and rest counts neither either, so the fall and the
        energy always cover the same cycles. A level that drops out inside
        a run is compared across, so a dropout never takes a step alone.

        The level sensor and the power sensor may not update together. So
        rest stretches keep joining the run for ``MOVING_GRACE_S`` after the
        pack stops, and after that until the first level step, up to
        ``LATE_STEP_S``; rest stretches in the ``MOVING_GRACE_S`` before it
        moves join it too. A stretch joins with its energy, so a pack that
        feeds the house under ``FULL_IDLE_W`` reads right; only the pack's
        own use at rest reads it a little small, never big.
        """
        if dt <= 0 or flows != "measured":
            kind = "mixed"
            if dt <= 0:
                self._moving_at = None
        else:
            out_w = (s.battery_to_home_w + s.battery_to_ev_w
                     + s.battery_to_grid_w)
            discharge_w = (out_w if s.battery_discharge_w is None
                           else s.battery_discharge_w)
            kind = ("moving" if max(discharge_w, s.battery_charge_w)
                    > FULL_IDLE_W else "rest")
            self._span_out_j += out_w * dt
            self._span_in_j += s.battery_charge_w * dt
        was = self._span_kind
        self._span_kind = kind if was in (None, kind) else "mixed"
        if (not s.soc_available or s.soc is None
                or not math.isfinite(float(s.soc))):
            return
        soc = float(s.soc)
        last, self._last_soc = self._last_soc, soc
        kind, out_j, in_j = self._span_kind, self._span_out_j, self._span_in_j
        self._span_kind, self._span_out_j, self._span_in_j = None, 0.0, 0.0
        if last is None:
            return
        fall = last - soc
        if kind == "moving":
            before = [r for r in self._rest_fall
                      if now - r[0] <= MOVING_GRACE_S]
            self._rest_fall = []
            self._moving_join(fall + sum(r[1] for r in before),
                              out_j + sum(r[2] for r in before),
                              in_j + sum(r[3] for r in before))
            self._moving_at = now
            self._late_open = True
            return
        if kind != "rest":
            self._rest_fall = []
            return
        age = None if self._moving_at is None else now - self._moving_at
        if age is not None and age <= MOVING_GRACE_S:
            self._moving_join(fall, out_j, in_j)
            return
        if age is not None and self._late_open and age <= LATE_STEP_S:
            if fall >= 0:
                self._moving_join(fall, out_j, in_j)
                if fall > 0:
                    self._late_open = False
                return
            # a level that ticks up once the load stops is not the run's fall
            self._late_open = False
        self._moving_at = None
        self._rest_fall = [r for r in self._rest_fall
                           if now - r[0] <= MOVING_GRACE_S]
        self._rest_fall.append((now, fall, out_j, in_j))

    def _moving_join(self, fall: float, out_j: float, in_j: float) -> None:
        """(#1578) A stretch's level fall and energy join the size's count."""
        self._moving_soc += fall
        self._moving_out_j += out_j
        self._moving_in_j += in_j

    def _own_full_off(self) -> None:
        """(#1600) The packs are not (or no longer) full at their level."""
        self._own_full_since = None
        self.own_full_now = False
        self._own_clip_pending_s = 0.0
        self._own_commanded = False

    def _own_full_step(self, now: float, dt: float, s: "Sample",
                       flows: str) -> None:
        """(#1600) One day sample of "stopped at their own level".

        A measured sample that shows it (``at_own_full``) starts the wait or
        keeps it; one that does not ends it. Held watts are no new proof
        either way: the wait goes on, but they confirm nothing; dark watts
        end it. The levels are the fresh readings', always. Once the wait has
        lasted ``FULL_DWELL_S`` the packs are full from its start, and the
        sun that went out meanwhile counts as clipped.

        A pack that later goes past its own level (``past_own_level``) shows
        the level is not where it stops: what the level gave today is taken
        back (the time full, the clipping), and it gives nothing more until
        the next record. 99 % still counts, as before."""
        if self._own_disproved:
            return
        if past_own_level(s.pack_levels):
            self._own_disproved = True
            if self._full_by_own:
                self._refill_full_at = None
                self._full_by_own = False
            self._clipped_s = max(0.0, self._clipped_s - self._own_clipped_s)
            self._own_clipped_s = 0.0
            self._own_full_off()
            return
        if not (s.soc_available and s.soc is not None
                and float(s.soc) < FULL_SOC and at_own_level(s.pack_levels)):
            self._own_full_off()
            return
        if s.commanded:
            self._own_commanded = True
        if flows == "held":
            if (self._own_full_since is not None and not self.own_full_now
                    and dt > 0 and s.export_w > CLIP_EXPORT_W):
                self._own_clip_pending_s += dt
            return
        if flows != "measured" or not at_own_full(
                s.soc, s.pack_levels, moves_w=s.pack_moves_w,
                export_w=s.export_w):
            self._own_full_off()
            return
        if self._own_full_since is None:
            self._own_full_since = now
            self._own_clip_pending_s = 0.0
            return
        if self.own_full_now:
            return
        if now - self._own_full_since >= FULL_DWELL_S:
            # this tick's own time is counted by the caller
            self.own_full_now = True
            if not self._own_commanded:
                self._remember_shown_levels(s.pack_levels)
            self._clipped_s += self._own_clip_pending_s
            self._own_clipped_s += self._own_clip_pending_s
            self._own_clip_pending_s = 0.0
        elif dt > 0:
            self._own_clip_pending_s += dt

    def _remember_shown_levels(self, pack_levels: Any) -> None:
        """(#1601) The packs have shown they stop at their levels: each pack
        with a level of its own keeps it. A pack with none keeps what it had
        (a level that drops out for a cycle is no news)."""
        for i, (_soc, full) in enumerate(_levels(pack_levels)):
            if full < FULL_SOC:
                self._shown_full[i] = full

    def _drop_passed_levels(self, pack_levels: Any) -> None:
        """(#1601) A pack more than ``END_MARGIN`` above its own end of charge
        (``past_own_level``) does not stop there: it loses that level. Past
        the level it showed counts too, while its level reads nothing."""
        for i, (soc, full) in enumerate(_levels(pack_levels)):
            shown = self._shown_full.get(i)
            if past_own_level(((soc, full),)) or (
                    shown is not None and past_own_level(((soc, shown),))):
                self._shown_full.pop(i, None)

    def shown_top(self, index: int, full: Any) -> bool:
        """(#1601) Has the pack at ``index`` shown it stops at ``full`` (its
        full level, ``full_soc_of`` of its end of charge)? A level it has
        not shown, or one that changed since: no."""
        try:
            shown = self._shown_full.get(int(index))
            return shown is not None and abs(shown - float(full)) < 0.01
        except (TypeError, ValueError):
            return False

    # ── reads ────────────────────────────────────────────────────

    @property
    def _flows_balanced(self) -> bool:
        """Did the pack's books balance for long enough to trust this night?

        Derived from the accumulated violation time rather than latched on the
        first bad sample: sensors read microseconds apart disagree constantly,
        and a night is ten hours long.
        """
        from .flow_invariant import VIOLATION_TOLERANCE_S
        return self._flow_violation_s <= VIOLATION_TOLERANCE_S

    @_flows_balanced.setter
    def _flows_balanced(self, value: Any) -> None:
        # Restoring a persisted verdict: a stored False means the night had
        # already spent its tolerance, so carry that across the restart.
        from .flow_invariant import VIOLATION_TOLERANCE_S
        if not value:
            self._flow_violation_s = max(
                getattr(self, "_flow_violation_s", 0.0),
                VIOLATION_TOLERANCE_S + 1.0)

    def _night_gap(self) -> float:
        """The gap that belongs to the night (#837) — frozen at dawn, or the
        live total while the night is still running."""
        return (self._night_gap_s if self._night_gap_s is not None
                else self._gap_s)

    def _unbridged_gap_s(self) -> float:
        """Sampling time no measurement covers — the only kind that should
        still refuse a night."""
        return max(0.0, self._night_gap() - self._bridged_s)

    def _bridge_hole(self, dt: float, s: "Sample",
                     in_night: bool = True) -> None:
        """Recover a sampling hole's energy from the battery's own SOC.

        Only ever ADDS: an SOC that rose across the hole means the pack was
        charging, which is not negative house demand and must not shrink what
        the night measured.

        The recovered energy is attributed to the house. When some of it
        actually went to the car or the grid this over-states the drain — on
        purpose. A larger drain means a larger reserve and less spending, and
        of the two ways to be wrong that is the one that cannot strand anyone.

        A hole it cannot measure (no SOC either side, no configured capacity,
        or an SOC jump too large to be real) leaves the night refused, which is
        the honest outcome: better an unusable night than a confidently wrong
        one.

        (#1045) A hole that ends after dawn hands its energy to the night, so
        the SOC it ended on is the night's morning value too. Without that the
        energy covers more time than the SOC span, and the capacity reader
        reads the pack big.
        """
        if self._phase != "night":
            return
        cap = self.capacity_kwh
        before = self._soc_morning if self._soc_morning is not None else self._soc_start
        after = s.soc if s.soc_available else None

        if cap is None or cap <= 0 or before is None or after is None:
            self._bridge_failed = True
            return

        drop_pct = float(before) - float(after)
        if drop_pct <= 0:
            self._bridged_s += dt      # covered, and nothing left the pack
            # (#1045) …but something went IN. The drain must not shrink (see
            # above), and the charge must still be seen: the SOC span is net
            # of it, so a hole that hid a grid charge would read the pack big.
            self._charge_j += cap * -drop_pct / 100.0 * 3.6e6
            if not in_night:
                self._soc_morning = float(after)
            return

        # A pack cannot lose more than a plausible fraction of itself in the
        # time available. A sensor re-initialising after a reboot looks exactly
        # like a huge discharge, and believing it would poison the envelope.
        max_plausible_pct = min(100.0, 100.0 * (dt / 3600.0) * BRIDGE_MAX_C_RATE)
        if drop_pct > max_plausible_pct:
            self._bridge_failed = True
            return

        self._bridged_j += cap * drop_pct / 100.0 * 3.6e6
        self._bridged_s += dt
        if not in_night:
            self._soc_morning = float(after)

    @property
    def phase(self) -> str:
        return self._phase

    @property
    def forecast_kwh(self) -> Optional[float]:
        """The day's captured forecast, None until the first capture."""
        return self._forecast_kwh

    def current_record(self) -> Optional[Dict[str, Any]]:
        """The OPEN record once its night half is complete, else None.

        A record seals only when the next night begins, so a verdict that
        read sealed records alone would show last night's battery row in
        the evening. In the day phase the night half is already final —
        drained, refill-so-far and clipping-so-far all answer honestly.

        (#1599) It says ``day_open``: what the day has NOT done yet is not
        known until it ends. A refill that has not come by 08:52 may come by
        noon, so the review must not call it missed from this record.
        """
        if self._phase != "day":
            return None
        rec = self._record()
        rec["day_open"] = True
        return rec


    def _record(self) -> Dict[str, Any]:
        return {
            "date": self._date,
            "drain_kwh": round((self._drain_j + self._bridged_j) / 3.6e6, 3),
            "assist_kwh": round(self._assist_j / 3.6e6, 3),
            "export_kwh": round(self._export_j / 3.6e6, 3),
            # (#1045) What went back IN during the night — the SOC span is net.
            "charge_kwh": (round(self._charge_j / 3.6e6, 3)
                           if self._charge_known else None),
            # (#1578) The cycles the pack moved in: what the size is read from
            "moving_soc_pct": (round(self._moving_soc, 2)
                               if self._moving_known else None),
            "moving_out_kwh": (round(self._moving_out_j / 3.6e6, 3)
                               if self._moving_known else None),
            "moving_in_kwh": (round(self._moving_in_j / 3.6e6, 3)
                              if self._moving_known else None),
            "soc_start": self._soc_start,
            "soc_morning": self._soc_morning,
            "reserve_hit": self._reserve_hit,
            # How long the attributed flows exceeded the pack's discharge. On
            # the record so a rejected night can be argued with rather than
            # merely disbelieved.
            "flow_violation_s": round(self._flow_violation_s, 1),
            "bridged_kwh": round(self._bridged_j / 3.6e6, 3),
            "bridged_s": round(self._bridged_s, 1),
            "night_grid_kwh": round(self._night_grid_j / 3.6e6, 3),
            "day_home_kwh": round(self._day_home_j / 3.6e6, 3),
            "gap_s": round(self._night_gap_s if self._night_gap_s is not None
                           else self._gap_s, 1),
            "held_s": round(self._night_held_s if self._night_held_s is not None else self._held_s, 1),
            "flows_balanced": self._flows_balanced,
            # A night whose books do not balance is recorded and visible, but
            # is not evidence: its drain is inflated by whatever inflated the
            # flows, and an inflated drain teaches #778 that the house needs
            # more overnight than it does.
            # A hole the pack itself covered is no longer a reason to refuse
            # the night — that is the whole point of the bridge. Only holes it
            # could NOT measure still count against the tolerance.
            "trainable": (self._unbridged_gap_s() <= GAP_TOLERANCE_S
                          and self._soc_seen and self._flows_balanced
                          and not self._bridge_failed),
            "refill_full_at": self._refill_full_at,
            "clipped_hours": round(self._clipped_s / 3600.0, 2),
            "forecast_kwh": self._forecast_kwh,
            "refill_promised": self._refill_promised,
            "outdoor_temp_c": self._temp_c,
        }

    def sealed(self) -> List[Dict[str, Any]]:
        return list(self._sealed)

    def _prune(self) -> None:
        """Keep ``max_nights`` records. (#1540) The newest ones that measured
        the battery's size are set aside for ``capacity_records``."""
        aged = self._sealed[:-self.max_nights]
        self._sealed = self._sealed[-self.max_nights:]
        if aged:
            self._capacity_nights = (
                self._capacity_nights
                + [r for r in aged if capacity_progress([r])])[-MIN_SAMPLES:]

    def capacity_records(self) -> List[Dict[str, Any]]:
        """(#1540) The records the battery's size is measured from: the kept
        nights, and older ones only while those are too few. In winter hardly
        a night uses enough of the battery, and SEM forgot what it had
        measured. No other reader gets the older nights."""
        missing = MIN_SAMPLES - capacity_progress(self._sealed)
        if missing <= 0:
            return self.sealed()
        have = {r.get("date") for r in self._sealed}
        newest = max((d for r in self._sealed if (d := _day(r))), default=None)
        old = [r for r in self._capacity_nights
               if r.get("date") not in have and newest is not None
               and (day := _day(r)) is not None
               and (newest - day).days <= MAX_CAPACITY_NIGHT_AGE_DAYS]
        return old[-missing:] + self.sealed()

    def replace_sealed(self, records: Any) -> None:
        """(#815) Swap the sealed history wholesale — the backfill's write.

        Pruned by ``max_nights`` exactly as the seal path prunes, so the
        window is decided in one place regardless of who wrote the records.
        The night in flight is untouched: this replaces history, never the
        measurement in progress.
        """
        self._sealed = [r for r in (records or []) if isinstance(r, dict)]
        self._prune()

    # ── persistence (restart mid-night must not halve the record) ──

    def to_dict(self) -> Dict[str, Any]:
        return {
            "phase": self._phase, "date": self._date,
            "last_ts": self._last_ts,
            "drain_j": self._drain_j, "assist_j": self._assist_j,
            "export_j": self._export_j, "charge_j": self._charge_j,
            "charge_known": self._charge_known,
            "moving_soc": self._moving_soc,
            "moving_out_j": self._moving_out_j,
            "moving_in_j": self._moving_in_j,
            "last_soc": self._last_soc,
            "moving_at": self._moving_at,
            "moving_known": self._moving_known,
            "gap_s": self._gap_s,
            "reserve_hit": self._reserve_hit,
            "soc_start": self._soc_start,
            "soc_morning": self._soc_morning,
            "soc_seen": self._soc_seen, "temp_c": self._temp_c,
            "forecast_kwh": self._forecast_kwh,
            "refill_promised": self._refill_promised,
            "refill_full_at": self._refill_full_at,
            "clipped_s": self._clipped_s,
            # (#1600) what the packs' own level gave, so a restart can still
            # take it back when a pack goes past that level later the day
            "full_by_own": self._full_by_own,
            "own_clipped_s": self._own_clipped_s,
            "own_disproved": self._own_disproved,
            # (#1601) the levels the packs have shown they stop at
            "shown_full": {str(i): v for i, v in self._shown_full.items()},
            "night_grid_j": self._night_grid_j,
            "day_home_j": self._day_home_j,
            "held_s": self._held_s,
            "night_gap_s": self._night_gap_s,
            "night_held_s": self._night_held_s,
            # (#778/#800) The conservation verdict and the bridge ledger. These
            # MUST persist: a restart is exactly when they matter, and a
            # tracker that forgets them re-opens the night believing its books
            # balanced and no hole was ever covered.
            "flows_balanced": self._flows_balanced,
            "flow_violation_s": self._flow_violation_s,
            "bridged_j": self._bridged_j,
            "bridged_s": self._bridged_s,
            "bridge_failed": self._bridge_failed,
            "sealed": list(self._sealed),
            "capacity_nights": list(self._capacity_nights),
        }

    def from_dict(self, d: Optional[Dict[str, Any]]) -> None:
        if not isinstance(d, dict) or not d:
            return
        self._phase = str(d.get("phase", "idle"))
        self._date = d.get("date")
        # A restart IS a hole in the sampling — the next tick's dt spans
        # the reboot and the gap guard prices it honestly. Keeping
        # last_ts persisted does exactly that; forcing it to None would
        # integrate across the outage instead.
        self._last_ts = d.get("last_ts")
        self._drain_j = float(d.get("drain_j", 0.0) or 0.0)
        # Default True: a store written before this field existed describes a
        # night nobody checked, not a night that failed.
        # Order matters: the duration is the truth and the boolean is only a
        # fallback for a store written before the duration existed. Setting
        # the boolean first would be undone by the line after it.
        self._flow_violation_s = float(d.get("flow_violation_s", 0.0) or 0.0)
        if "flow_violation_s" not in d:
            self._flows_balanced = bool(d.get("flows_balanced", True))
        self._bridged_j = float(d.get("bridged_j", 0.0) or 0.0)
        self._bridged_s = float(d.get("bridged_s", 0.0) or 0.0)
        self._bridge_failed = bool(d.get("bridge_failed", False))
        self._assist_j = float(d.get("assist_j", 0.0) or 0.0)
        self._export_j = float(d.get("export_j", 0.0) or 0.0)
        self._charge_j = float(d.get("charge_j", 0.0) or 0.0)
        self._charge_known = bool(d.get("charge_known", "charge_j" in d))
        # (#1578) A store from before counted no cycles apart: that night's
        # size is not known.
        # A damaged count is not known either: one bad part beside good ones
        # would read the night big or small.
        counts = [_finite_or_none(d.get(k))
                  for k in ("moving_soc", "moving_out_j", "moving_in_j")]
        self._moving_known = (all(c is not None for c in counts)
                              and d.get("moving_known") is not False)
        self._moving_soc, self._moving_out_j, self._moving_in_j = (
            c or 0.0 for c in counts)
        self._last_soc = _finite_or_none(d.get("last_soc"))
        self._moving_at = _finite_or_none(d.get("moving_at"))
        self._gap_s = float(d.get("gap_s", 0.0) or 0.0)
        self._reserve_hit = bool(d.get("reserve_hit", False))
        self._soc_start = d.get("soc_start")
        self._soc_morning = d.get("soc_morning")
        self._soc_seen = bool(d.get("soc_seen", False))
        self._temp_c = d.get("temp_c")
        self._forecast_kwh = d.get("forecast_kwh")
        # (#1599) A store from before has no promise: none is made for it.
        promised = d.get("refill_promised")
        self._refill_promised = promised if isinstance(promised, bool) else None
        self._refill_full_at = d.get("refill_full_at")
        self._clipped_s = float(d.get("clipped_s", 0.0) or 0.0)
        # (#1600) A store from before has none: nothing came from a level.
        self._full_by_own = d.get("full_by_own") is True
        self._own_disproved = d.get("own_disproved") is True
        self._shown_full = _shown_levels(d.get("shown_full"))
        try:
            own_clip = float(d.get("own_clipped_s", 0.0) or 0.0)
        except (TypeError, ValueError):
            own_clip = 0.0
        self._own_clipped_s = (min(own_clip, self._clipped_s)
                               if own_clip == own_clip and own_clip > 0 else 0.0)
        self._night_grid_j = float(d.get("night_grid_j", 0.0) or 0.0)
        self._day_home_j = float(d.get("day_home_j", 0.0) or 0.0)
        self._held_s = float(d.get("held_s", 0.0) or 0.0)
        self._night_gap_s = d.get("night_gap_s")
        self._night_held_s = d.get("night_held_s")
        # (#837) One-time migration. A state written before the freeze
        # existed, restored into the DAY phase, has a night that already
        # flipped and nothing frozen for it — so it would go on absorbing the
        # rest of the day exactly as before. Freeze what it has: at worst that
        # under-counts a gap the old code would have mis-attributed to the
        # night anyway, and it lets the running instance seal an honest record
        # tonight instead of a day later.
        if self._phase == "day" and self._night_gap_s is None:
            self._night_gap_s = self._gap_s
            self._night_held_s = self._held_s
        older = d.get("capacity_nights")
        if isinstance(older, list):
            self._capacity_nights = [
                r for r in older if isinstance(r, dict)][-MIN_SAMPLES:]
        sealed = d.get("sealed")
        if isinstance(sealed, list):
            self._sealed = [r for r in sealed if isinstance(r, dict)]
            self._prune()
