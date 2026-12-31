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

from typing import Any, Dict, List, Optional, Tuple

import logging

from .watts_per_amp import predict_watts

_LOGGER = logging.getLogger(__name__)

#: The longest one step stays unseen. Covers SEM's median (one cycle) and a
#: charger integration that polls up to ~45 s; a car that never follows its
#: setpoint is trusted on its reading again after this.
OWN_STEP_MAX_S: float = 60.0
#: A house move past this many times the car's step is not the car's alone.
#: Room for the house's own noise beside the step (a fridge, a pump).
AMBIGUOUS_FACTOR: float = 1.5


class OwnStepWatch:
    """Every charger's last setpoint step until its reading shows it.

    Call :meth:`update_all` once per cycle, BEFORE the charger decisions,
    with the setpoint SEM last wrote to each charger (0 when it wrote none).
    The answer is, per charger, the signed watts of SEM's own step the meter
    shows and the reading does not: positive after a raise, negative after
    a cut. Add it to the reading to get the car's draw as the meter sees it.

    The house figure is the meter less every car's reading. Its move since
    the last cycle's corrected house (that figure less last cycle's
    credits) is what the open steps may explain. Each step is bounded by
    the step itself (from the last steady setpoint) and by the gap between
    the new setpoint's draw and the reading. A move past
    ``AMBIGUOUS_FACTOR`` times the open steps is not the cars' alone, and
    steps open both ways cannot be told apart: then nothing is credited and
    the readings stand, as before."""

    def __init__(self) -> None:
        self._last_setpoint: Dict[str, float] = {}
        #: what the setpoint drew on the last steady cycle — the step's base
        self._ref_expected_w: Dict[str, float] = {}
        #: when the first step still unseen was noticed (monotonic s)
        self._open_since: Dict[str, float] = {}
        #: last cycle's house figure less last cycle's credits
        self._corrected_house_w: Optional[float] = None

    def in_flight(self, cid: str) -> bool:
        """Is a step of SEM's own still unseen on this charger's reading?
        The W/A learner must not pair the new setpoint with the old draw."""
        return cid in self._open_since

    def forget(self, cid: str) -> None:
        """No car, no session: nothing of this charger is in flight."""
        self._last_setpoint.pop(cid, None)
        self._ref_expected_w.pop(cid, None)
        self._open_since.pop(cid, None)

    def update(self, cid: str, *, now: float, setpoint_a: float,
               expected_w: float, reading_w: float,
               house_w: Optional[float], tolerance_w: float) -> float:
        """:meth:`update_all` for an install with this one charger."""
        return self.update_all(
            now, [(cid, setpoint_a, expected_w, reading_w, tolerance_w)],
            house_w).get(cid, 0.0)

    def update_all(self, now: float, units: List[Tuple[str, float, float, float, float]],
                   house_w: Optional[float]) -> Dict[str, float]:
        """One cycle. ``units``: ``(cid, setpoint_a, expected_w, reading_w,
        tolerance_w)`` per charger — ``expected_w`` what the setpoint draws,
        sized the way the slot guard sizes it; ``reading_w`` the charger's
        power as every decision reads it; a gap under ``tolerance_w`` is no
        step. ``house_w``: the meter less every car's reading, ``None``
        while the meter cannot be read."""
        bounds: Dict[str, float] = {}
        for cid, setpoint_a, expected_w, reading_w, tolerance_w in units:
            sp = float(setpoint_a or 0.0)
            last = self._last_setpoint.get(cid)
            self._last_setpoint[cid] = sp
            if last is not None and sp != last and sp > 0.0:
                self._open_since.setdefault(cid, now)
            since = self._open_since.get(cid)
            gap_w = float(expected_w) - float(reading_w)
            if (sp <= 0.0 or since is None or now - since > OWN_STEP_MAX_S
                    or abs(gap_w) <= max(0.0, float(tolerance_w))):
                # nothing in flight: this setpoint is the next step's base
                self._open_since.pop(cid, None)
                self._ref_expected_w[cid] = float(expected_w)
                continue
            step_w = float(expected_w) - self._ref_expected_w.get(cid, 0.0)
            if step_w * gap_w <= 0.0:
                continue        # the reading is past the step, or the other way
            bounds[cid] = gap_w if abs(gap_w) < abs(step_w) else step_w
        prev = self._corrected_house_w
        credits: Dict[str, float] = {}
        if house_w is not None and prev is not None and bounds:
            total_w = sum(bounds.values())
            mixed = (any(b > 0 for b in bounds.values())
                     and any(b < 0 for b in bounds.values()))
            moved_w = float(house_w) - prev
            if (not mixed and moved_w * total_w > 0.0
                    and abs(moved_w) <= AMBIGUOUS_FACTOR * abs(total_w)):
                share = min(1.0, moved_w / total_w)
                credits = {cid: b * share for cid, b in bounds.items()}
        self._corrected_house_w = (
            None if house_w is None
            else float(house_w) - sum(credits.values()))
        return credits


def _guard_watts(coord: Any, cid: str, cfg: Dict[str, Any], amps: float) -> float:
    """What ``amps`` draws as the slot guard prices it: this charger's
    measured W/A table over the phases its view runs on (``build_view``:
    the configured count, or the one SEM set on a switching charger)."""
    if amps <= 0:
        return 0.0
    conf = getattr(coord, "config", None) or {}
    phases = cfg.get("ev_phases") or conf.get("ev_phases") or 3
    if cfg.get("ev_phase_switching_enabled", False):
        active = coord._active_phases_for(cid)
        if active in (1, 3):
            phases = active
    volt = cfg.get("ev_voltage") or conf.get("ev_voltage") or 230
    return float(predict_watts(coord._wpa_table_for(cid) or {}, amps,
                               float(phases) * float(volt)))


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
    readings: Dict[str, float] = {}
    for cid in sorted(str(c) for c in devices):
        try:
            if cid in per:
                readings[cid] = float(per[cid] or 0.0)
            elif len(devices) == 1:
                # one charger, no sensor of its own: build_view gives the
                # guard the fleet figure, so the watch reads the same one
                fleet = getattr(power, "ev_power", 0.0)  # FLEET-READ: one charger
                as_total = getattr(fleet, "as_fleet_total", None)
                readings[cid] = float(
                    as_total("one charger: its own draw (#1580)")
                    if callable(as_total) else (fleet or 0.0))
            else:
                watch.forget(cid)
        except (TypeError, ValueError):
            watch.forget(cid)
    house_w: Optional[float] = None
    if not bool(getattr(power, "grid_power_unavailable", False)):
        try:
            grid_w = max(0.0, float(getattr(power, "grid_import_power", 0.0) or 0.0))
            house_w = max(0.0, grid_w - sum(readings.values()))
        except (TypeError, ValueError):
            house_w = None
    observer = bool(getattr(coord, "_observer_mode", False))
    units: List[Tuple[str, float, float, float, float]] = []
    for cid, reading_w in readings.items():
        try:
            setpoint = 0.0 if observer else float(
                getattr(devices.get(cid), "_current_setpoint", 0.0) or 0.0)
            cfg = dict(coord._ev_charger_cfg(cid) or {})
            units.append((cid, setpoint, _guard_watts(coord, cid, cfg, setpoint),
                          reading_w, 0.5 * _guard_watts(coord, cid, cfg, 1.0)))
        except Exception:  # noqa: BLE001 — a watch must never cost a cycle
            _LOGGER.debug("own step watch skipped for %s (#1580)", cid,
                          exc_info=True)
            watch.forget(cid)
    try:
        out = {cid: w for cid, w in watch.update_all(now, units, house_w).items() if w}
    except Exception:  # noqa: BLE001 — a watch must never cost a cycle
        _LOGGER.debug("own step watch skipped (#1580)", exc_info=True)
        out = {}
    return out


def house_shift_w(own_step: Any, *, held: bool, clamped_w: float) -> float:
    """(#1580) Watts of the cars' own steps sitting in this cycle's house
    figure. ``home = solar + grid − battery − car`` takes the car from its
    reading, so while the reading trails the meter the car's own step sits
    in the house: +460 W after a 2 A raise on one phase, −460 W after a cut.
    0 while the house figure is a hold or was clamped this cycle
    (``_smooth_home_consumption``, #660): those already stand in for the
    house, and taking the step out again would count it twice."""
    if held or float(clamped_w or 0.0) > 0.0:
        return 0.0
    try:
        return sum(float(v or 0.0) for v in dict(own_step or {}).values())
    except (TypeError, ValueError):
        return 0.0


def house_without_own_step_w(home_w: float, shift_w: Any) -> float:
    """(#1580) The house figure with the cars' own unseen steps taken out
    (:func:`house_shift_w`). Every battery check against the peak limit
    and the charger's house read it (forced charge room, peak cover, the
    solar surplus)."""
    try:
        shift = float(shift_w or 0.0)
    except (TypeError, ValueError):
        shift = 0.0
    return max(0.0, float(home_w or 0.0) - shift)
