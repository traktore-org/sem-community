"""(#1538) After a start, a car that already charges is left as it is until SEM
can decide.

What happened (production, 23.12): a car charged at 8 A by day in Sun +
tariff. Home Assistant restarted. SEM's first cycle read the sun as 0 W, the
battery level as unknown, and had no plan yet, so the day rule fell to "sun
only" and the car was stopped; the relay's minimum off time then kept it off
for minutes.

The rule: while an input the charger's decision reads is missing, SEM's own
session keeps its current (the keep-alive writes go on, so the box's failsafe
never decides), and a charge SEM did not start gets no command at all.

One clock: the wall time of the first cycle that looked, saved with the
session, ``FORECAST_PLAN_WAIT_S`` long. A reload does not begin it again;
only SEM deciding to charge with everything read does. A saved session
without it (an older SEM) is not held.
"""
from __future__ import annotations

import logging
import math
import time
from dataclasses import dataclass
from typing import Any, cast

from . import reason_codes as RC
from .charge_stability import LATCH_HOLD_S, SURPLUS_DAY_MODES
from .charger_types import ChargerDecision, ChargerIntent, rewrite
from .thin_sun import NOT_EVALUATED, PACK_FEEDS_CAR_W

_LOGGER = logging.getLogger(__name__)

_CHARGE = (ChargerIntent.CHARGE_AT_AMPS, ChargerIntent.CHARGE_MAX)
#: A draw at or above this share of what SEM's last current buys is that
#: current; below it the box fell back to a lower one.
_SAME_DRAW = 0.75
_TARGET_KEYS = ("ev_target_type", "ev_target_mode", "daily_ev_target",
                "daily_ev_target_max", "ev_target_soc", "ev_target_soc_max")


@dataclass
class _Hold:
    """One charger's wait."""

    owned: bool                 # SEM ran this session before the start
    saved_a: int                # the last current SEM set, 0 = none
    asked: list[Any]            # the mode and the target it charges for
    since: float | None         # wall time the wait began, None = free
    done: bool
    amps: int = 0               # 0: not seen drawing yet
    last_draw: float = 0.0
    held_at: float | None = None      # the cycle the current was kept last
    silent_at: float | None = None    # the cycle SEM sent nothing last


def _book(host: Any) -> dict[str, _Hold]:
    book = getattr(host, "_restart_holds", None)
    if not isinstance(book, dict):
        book = {}
        host._restart_holds = book
    return book


def keep_saved_rows(host: Any, state: Any) -> None:
    """Keep what the store says about each charger's session. The restore
    runs in the first cycle, before setup has built the chargers, so it
    cannot put these on the devices."""
    host._chargers_before_start = {
        str(cid): row
        for cid, row in ((state or {}).get("chargers") or {}).items()
        if isinstance(row, dict)}


def _saved_row(host: Any, cid: str) -> dict[str, Any]:
    rows = getattr(host, "_chargers_before_start", None)
    row = rows.get(cid) if isinstance(rows, dict) else None
    return row if isinstance(row, dict) else {}


def saved_fields(host: Any, cid: str) -> dict[str, Any]:
    """What this charger's stored session row gets on top."""
    rec = _book(host).get(cid)
    if rec is None:             # not decided for yet (a mode with no night)
        old = _saved_row(host, cid).get("wait")
        return {"wait": old if isinstance(old, dict)
                else {"since": None, "asked": None}}
    out: dict[str, Any] = {"wait": {"since": rec.since, "asked": rec.asked}}
    if not rec.done:
        # the device knows nothing yet: a second restart still has to
        out.update(session_active=rec.owned, current_setpoint=rec.saved_a)
    return out


def holding(host: Any, cid: str, now: float) -> bool:
    """Did the wait keep this charger's current THIS cycle?"""
    rec = _book(host).get(cid)
    return bool(rec is not None and rec.held_at == now)


def hands_off(host: Any, cid: str, now: float) -> bool:
    """Is this a charge SEM did not start, in the wait, THIS cycle?"""
    rec = _book(host).get(cid)
    return bool(rec is not None and rec.silent_at == now)


def kept_going(host: Any) -> set[str]:
    """The chargers whose current the wait keeps: the house battery stays at
    the house load beside them, as beside a charge the grid pays."""
    now = time.monotonic()
    return {cid for cid, rec in _book(host).items()
            if not rec.done and rec.held_at is not None
            and now - rec.held_at < LATCH_HOLD_S}


def _saved_amps(row: dict[str, Any]) -> int:
    try:
        amps = float(row.get("current_setpoint") or 0.0)
        return int(round(amps)) if math.isfinite(amps) else 0
    except (TypeError, ValueError):
        return 0


def _plan_stands(host: Any) -> bool:
    """A plan of this day or night, restored or new. Before the loads are
    back the tick has not looked at a restored one yet."""
    return (getattr(host, "_runtimes_restored", True) is not False
            and getattr(host, "_shadow_plan_date", None) is not None)


def missing_input(host: Any, cid: str, view: Any, charger_cfg: Any,
                  power: Any) -> str:
    """What this charger's decision reads and SEM does not have yet; ``""``
    when it has everything."""
    from . import coordinator as _c
    if view.mode not in SURPLUS_DAY_MODES:
        return ""               # full power reads neither sensor nor plan
    needs = view.target_kwh is not None and view.target_kwh > 0.1
    if view.fleet.is_night:
        # the night rule reads the clock, the car's need and the plan
        if (needs and getattr(host, "_energy_plan_actuation", False)
                and not _plan_stands(host)):
            return "the plan"
        return ""
    if view.fleet.inputs_degraded:
        return "the power sensors"
    if not _c.battery_soc_ready_for_plan(host, power):
        return "the battery level"
    if needs and _c._sun_tariff_day_of(host, charger_cfg):
        if not _plan_stands(host):
            return "the plan"
        # not evaluated = the plan came without its hours: nothing brings them
        if (view.thin_sun not in (None, NOT_EVALUATED)
                and view.thin_sun.import_now is None):
            return "the price"
    return ""


def _amps_now(adapter: Any, view: Any, saved_a: int) -> int:
    """The current to keep: what the box says it offers, else SEM's last one
    (or less, when the draw says the box fell back). Never above SEM's last."""
    from .decide import amps_from_watts, effective_min_amps
    from .units import current_state_to_amps
    from .watts_per_amp import predict_watts
    dev = getattr(adapter, "_device", None)
    cfg = view.config if isinstance(view.config, dict) else {}
    lo = max(effective_min_amps(cfg, 6),
             int(getattr(adapter, "min_current_a", 6) or 6))
    hi = max(lo, min(int(getattr(adapter, "max_current_a", 32) or 32),
                     int(cfg.get("ev_max_current") or 32)))
    if saved_a >= lo:
        hi = min(hi, saved_a)
    states = getattr(getattr(dev, "hass", None), "states", None)
    for key in ("current_sensor_entity_id", "current_entity_id"):
        eid = getattr(dev, key, None)
        if states is None or not isinstance(eid, str) or not eid:
            continue
        offer = current_state_to_amps(states.get(eid))
        if offer is not None and offer >= lo - 0.5:
            return min(hi, max(lo, int(round(offer))))
    phases = int(cfg.get("ev_phases") or 3)
    volts = int(cfg.get("ev_voltage") or 230)
    watts = float(view.power.power_w or 0.0)
    if saved_a >= lo and (
            not getattr(view.power, "power_known", True)
            or watts >= _SAME_DRAW * predict_watts(
                view.wpa_table, hi, phases * volts)):
        return hi
    # 5 % for the voltage: 8 A at 225 V is 8 A, not 7
    return min(hi, max(lo, amps_from_watts(
        watts * 1.05, phases, volts, view.wpa_table)))


def _battery_feeds_car(view: Any) -> bool:
    """The battery gives more than the house takes. With the grid sensor dark
    the house reads 0 W, so any discharge counts: not known to be the house."""
    f = view.fleet
    return bool(float(f.battery_discharge_w or 0.0)
                - float(f.home_w or 0.0) > PACK_FEEDS_CAR_W)


def step(host: Any, cid: str, decision: ChargerDecision, view: Any,
         adapter: Any, reconciler: Any, *, charger_cfg: dict[str, Any],
         power: Any, now: float, yielded: bool = False,
         skipped: bool = False) -> ChargerDecision:
    """The decision, or "keep charging as it is" while SEM waits. ``now`` is
    the cycle's monotonic clock."""
    from .charger_reconciler import charger_draws
    from .coordinator import FORECAST_PLAN_WAIT_S
    from .decide import peak_limits
    from .ev_control import _plug_reading_known
    wall = time.time()
    house = getattr(host, "config", None) or {}
    asked = [view.mode, *(charger_cfg.get(k, house.get(k)) for k in _TARGET_KEYS)]
    rec = _book(host).get(cid)
    if rec is None:
        row = _saved_row(host, cid)
        saved = row.get("wait")
        known = isinstance(saved, dict) and "since" in saved
        wait: dict[str, Any] = saved if isinstance(saved, dict) else {}
        since = wait.get("since")
        rec = _book(host)[cid] = _Hold(
            owned=row.get("session_active") is True, saved_a=_saved_amps(row),
            asked=(wait.get("asked") or []) if known else asked,
            since=wall if known and since is None else since, done=not known)
        if known and since is None:
            host._restart_wait_began = True     # the coordinator writes it to disk
    changed, rec.asked = rec.asked != asked, asked
    missing = missing_input(host, cid, view, charger_cfg, power)
    decided = not missing and not yielded and decision.intent in _CHARGE
    dev = getattr(adapter, "_device", None)

    def _end(why: str) -> ChargerDecision:
        """For good. The stability layer is told nothing: its stop delay and
        its dark-sensor hold (#818) must not run on after a stop."""
        assert rec is not None
        rec.done = True
        if rec.amps:
            _LOGGER.info("restart: %s — SEM decides for the car again (%s)",
                         cid, why)
        if decided:
            rec.since = None
        return decision

    if rec.done:
        if decided:
            rec.since = None    # SEM charges by its own decision: free again
        return decision
    if (not isinstance(rec.since, (int, float))
            or not 0.0 <= wall - rec.since < FORECAST_PLAN_WAIT_S):
        return _end("the wait is over")
    if yielded:
        return decision         # SEM sends nothing; its signal may still turn
    plug_read = _plug_reading_known(host, charger_cfg)
    if (changed or view.mode not in SURPLUS_DAY_MODES or skipped
            or decision.intent in (ChargerIntent.RELEASE, ChargerIntent.DISABLE)
            or decision.reason_code in (RC.CHARGER_FULL, RC.CHARGER_MIN_DONE)
            or (view.power.car_absent and plug_read)):
        return _end(decision.reason)
    # a start/stop switch that reads off was put there: never switched back
    switch = getattr(adapter, "enable_state", None)
    stopped = callable(switch) and switch()[0] is False
    draws = (False if stopped else
             charger_draws(adapter, view.power, plug_reading_known=plug_read))
    if draws is False:
        # a car that pulses comes back within the latch time
        if stopped or not rec.amps or now - rec.last_draw > LATCH_HOLD_S:
            if rec.held_at is not None and dev is not None:
                dev._session_active = False     # the next start is a full one
            return _end("the car does not charge")
        return decision
    if view.power.car_absent:
        return decision         # nothing of it reads yet, and nothing is sent
    if not missing:
        if rec.owned and rec.amps:
            # SEM's own session goes on: its stop delay applies again
            host._charge_stability.adopt(cid, rec.amps, now)
        return _end("sensors and plan are there")
    if _battery_feeds_car(view):
        return _end("the battery feeds the car")
    if draws:
        rec.last_draw = now
        if not rec.amps:
            rec.amps = _amps_now(adapter, view, rec.saved_a if rec.owned else 0)
            _LOGGER.info(
                "restart: %s already charges at %d A — left as it is until %s "
                "can be read", cid, rec.amps, missing)
    amps = rec.amps or (_amps_now(adapter, view, rec.saved_a) if rec.owned else 0)
    kept = cast(ChargerDecision, rewrite(
        decision, intent=ChargerIntent.CHARGE_AT_AMPS, commanded_amps=amps,
        budget_w=0.0, redirect_w=0.0, assist_w=0.0, bridgeable=True,
        capped_by_limit=False, peak_paused=False, safety_stop=False,
        reason=(f"restart: {missing} not read yet — the car charges on"
                + (f" at {amps}A" if rec.owned else ", SEM did not start it")
                + f" — {decision.reason}"),
        reason_code=RC.CHARGER_INPUTS_MISSING, reason_params={}))
    # the peak limits judged the decision this replaces: ask them again
    kept = peak_limits(kept, view)
    if kept.intent not in _CHARGE:
        return kept             # the peak limit stops it, as always
    if not rec.owned:
        rec.silent_at = now
        return kept
    rec.held_at = now
    if not getattr(host, "_observer_mode", False):
        # it runs already: no start sequence (some cars get a stop in it),
        # and no minimum on time from a close SEM did not make
        if dev is not None:
            dev._session_active = True
        if draws:
            reconciler.adopt_running()
    return kept
