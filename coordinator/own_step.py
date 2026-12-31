"""(#1580) SEM's own current step, while the charger's reading does not show it yet.

The grid meter and the charger's power sensor are not read on one clock.
SEM puts a median of three on the charger's power (``_smooth_ev_power``,
against one-cycle 0 W blips), and the charger's own integration polls on
its own timer; the grid meter is neither. So for a cycle or more after SEM
changes the current, the meter already carries the new draw and the
charger's reading still says the old one.

Every reader that takes "the meter less this charger" then sees the car's
own step as somebody else's load. The 15-minute slot guard
(``decide.clamp_to_peak_slot``) did exactly that: it raised the car 6 → 8 A,
read the extra 470 W as the house, clamped back to 6 A at once (a limit
lands at once, #905), waited out the 30 s debounce and raised again —
40 writes in 40 minutes under a 3.4 kW limit (#1580, ABB Terra, one phase).

This watch says how much of the meter's change since SEM's step is the
car's own: never more than the gap between what the new setpoint draws and
what the reading still says, and only what the meter really moved. A car
that has not followed yet moved nothing on the meter, so nothing is
credited; a car that followed while its reading lags gets its own step
back. The watch ends when the reading shows the step, or after
``OWN_STEP_MAX_S`` for a car that never follows.
"""
from __future__ import annotations

from typing import Any, Dict, Optional

#: The longest one step stays unseen. Covers SEM's median (one cycle) and a
#: charger integration that polls up to ~45 s; a car that never follows its
#: setpoint is trusted on its reading again after this.
OWN_STEP_MAX_S: float = 60.0


class OwnStepWatch:
    """Per charger: SEM's last setpoint step until the reading shows it.

    Call :meth:`update` once per cycle, BEFORE the charger decisions, with
    the setpoint SEM last wrote (0 when it wrote none). The answer is the
    signed watts of SEM's own step the meter shows and the reading does
    not: positive after a raise, negative after a cut, 0 otherwise. Add it
    to the reading to get the car's draw as the meter sees it."""

    def __init__(self) -> None:
        self._last_setpoint: Dict[str, float] = {}
        #: "the meter less this charger" on the last cycle with no step open
        self._ref_others_w: Dict[str, float] = {}
        #: when the first step still unseen was noticed (monotonic s)
        self._open_since: Dict[str, float] = {}

    def in_flight(self, cid: str) -> bool:
        """Is a step of SEM's own still unseen on this charger's reading?
        The W/A learner must not pair the new setpoint with the old draw."""
        return cid in self._open_since

    def forget(self, cid: str) -> None:
        """No car, no session: nothing of this charger is in flight."""
        self._last_setpoint.pop(cid, None)
        self._ref_others_w.pop(cid, None)
        self._open_since.pop(cid, None)

    def update(self, cid: str, *, now: float, setpoint_a: float,
               expected_w: float, reading_w: float,
               others_w: Optional[float], tolerance_w: float) -> float:
        """One cycle for one charger.

        ``expected_w``: what ``setpoint_a`` draws on this charger.
        ``reading_w``: the charger's own power, as every decision reads it.
        ``others_w``: the meter less ``reading_w`` (``None`` while the
        meter cannot be read). ``tolerance_w``: a gap this small is no step.
        """
        sp = float(setpoint_a or 0.0)
        last = self._last_setpoint.get(cid)
        self._last_setpoint[cid] = sp
        if others_w is None:
            # a blind meter says nothing about the step: credit nothing,
            # and keep the last good reference
            return 0.0
        if last is not None and sp != last and sp > 0.0:
            self._open_since.setdefault(cid, now)
        since = self._open_since.get(cid)
        gap_w = float(expected_w) - float(reading_w)
        if (sp <= 0.0 or since is None or now - since > OWN_STEP_MAX_S
                or abs(gap_w) <= max(0.0, float(tolerance_w))):
            # nothing in flight: this cycle's pair is the reference
            self._open_since.pop(cid, None)
            self._ref_others_w[cid] = float(others_w)
            return 0.0
        ref = self._ref_others_w.get(cid)
        if ref is None:
            return 0.0
        moved_w = float(others_w) - ref
        lo, hi = (0.0, gap_w) if gap_w > 0.0 else (gap_w, 0.0)
        return max(lo, min(hi, moved_w))


def own_step_by_charger(coord: Any, power: Any, now: float) -> Dict[str, float]:
    """(#1580) This cycle's unseen own step for every charger, in watts —
    ``FleetCycleState.own_step_w``. The reading is the one every charger
    decision reads (``build_view``: the charger's own smoothed power, the
    fleet power for one charger with no sensor of its own). Never raises:
    a charger it cannot judge has nothing in flight."""
    out: Dict[str, float] = {}
    watch = getattr(coord, "_own_step_watch", None)
    if watch is None:
        watch = OwnStepWatch()
        coord._own_step_watch = watch
    devices = dict(getattr(coord, "_ev_devices", None) or {})
    if not devices:
        return out
    per = dict(getattr(power, "ev_power_per_charger", None) or {})
    grid_known = not bool(getattr(power, "grid_power_unavailable", False))
    try:
        grid_w = max(0.0, float(getattr(power, "grid_import_power", 0.0) or 0.0))
    except (TypeError, ValueError):
        grid_known, grid_w = False, 0.0
    observer = bool(getattr(coord, "_observer_mode", False))
    for cid, ev_dev in devices.items():
        cid = str(cid)
        try:
            if cid in per:
                reading_w = float(per[cid] or 0.0)
            elif len(devices) == 1:
                # one charger, no sensor of its own: build_view gives the
                # guard the fleet figure, so the watch reads the same one
                fleet = getattr(power, "ev_power", 0.0)
                as_total = getattr(fleet, "as_fleet_total", None)
                reading_w = float(
                    as_total("one charger: its own draw (#1580)")
                    if callable(as_total) else (fleet or 0.0))
            else:
                watch.forget(cid)
                continue
            setpoint = 0.0 if observer else float(
                getattr(ev_dev, "_current_setpoint", 0.0) or 0.0)
            cfg = coord._ev_charger_cfg(cid)
            expected_w = (float(coord._ev_watts_for_amps(cid, cfg, setpoint))
                          if setpoint > 0 else 0.0)
            one_amp_w = float(coord._ev_watts_for_amps(cid, cfg, 1.0))
            others_w = (max(0.0, grid_w - min(reading_w, grid_w))
                        if grid_known else None)
            share = watch.update(
                cid, now=now, setpoint_a=setpoint, expected_w=expected_w,
                reading_w=reading_w, others_w=others_w,
                tolerance_w=0.5 * one_amp_w)
        except Exception:  # noqa: BLE001 — a watch must never cost a cycle
            watch.forget(cid)
            continue
        if share:
            out[cid] = share
    return out


def house_without_own_step_w(home_w: float, own_step: Any) -> float:
    """(#1580) The house balance with SEM's own unseen car step taken out.

    ``home = solar + grid − battery − car`` takes the car from its reading,
    so for the cycles the reading trails the meter the car's own step sits
    in the house: +470 W after a 2 A raise on one phase, −470 W after a
    cut. Every battery check against the peak limit read that as the house
    (the forced charge's room, the peak cover)."""
    try:
        moved = sum(float(v or 0.0) for v in dict(own_step or {}).values())
    except (TypeError, ValueError):
        moved = 0.0
    return max(0.0, float(home_w or 0.0) - moved)
