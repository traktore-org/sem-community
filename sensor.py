"""SEM Solar Energy Management sensors."""

from __future__ import annotations

from datetime import date, datetime, timedelta
import json
import logging
import math
import re
import time

from .consts.core import (
    RECORDER_ATTR_BUDGET_BYTES,
    SENSOR_DARK_READ_GRACE_S,
)
from .utils.attr_budget import fit_state_attributes
from .utils.never_back import (
    NEVER_BACK_MAX, RESET_SHARE, is_never_back, never_back,
)
from typing import Any, Dict, List, Optional

from homeassistant.components.sensor import (
    RestoreSensor,
    SensorEntityDescription,
    SensorDeviceClass,
    SensorStateClass,
)
from homeassistant.helpers.entity import EntityCategory
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    UnitOfPower,
    UnitOfEnergy,
    UnitOfElectricCurrent,
    UnitOfLength,
    UnitOfTemperature,
    UnitOfTime,
    PERCENTAGE,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.helpers import entity_registry as er

from .entity_sweep import report_built_keys
from homeassistant.helpers import label_registry as lr

from .utils.device_names import charger_display_name  # (#1053)
from .const import DOMAIN, SENSOR_LABEL_MAPPING
from .consts.labels import SEM_LABELS
from .coordinator import SEMCoordinator
from .coordinator.energy_calculator import GRID_CO2_KG_PER_KWH
from .coordinator.units import power_state_to_watts
from .ha_energy_reader import battery_units
from .coordinator.install_modules import (
    Module, keeps, kept_descriptions, presence_of, presence_summary,
)
from .features.device_axes import (
    has_control_handle as _has_control_handle,
    may_actuate as _may_actuate,
    user_hands_off as _user_hands_off,
)

type SEMConfigEntry = ConfigEntry[SEMCoordinator]

_LOGGER = logging.getLogger(__name__)

#: (#1176) TOTAL sensors that count by the car day, not the calendar day:
#: their ``last_reset`` is the car day's start. The per-charger daily rows
#: are TOTAL_INCREASING: no last_reset, a drop starts a new cycle.
CAR_DAY_SENSOR_KEYS = frozenset({"daily_ev_energy"})

#: (#1432) TOTAL sensors on a device's sunrise day, and the published start
#: of the period each counts. The rows roll at sunrise, not at midnight; with
#: no ``last_reset`` Home Assistant booked each sunrise drop as negative use.
DEVICE_DAY_SENSOR_STARTS = {
    "heat_pump_energy_today": "heat_pump_day_start",
    "heat_pump_energy_shifted_today": "heat_pump_day_start",
    "heat_pump_energy_month": "heat_pump_month_start",
    "heat_pump_energy_year": "heat_pump_year_start",
}

#: (#1432) TOTAL sensors whose None ``last_reset`` is meant: they never fall
#: back to 0 (lifetime totals), or a fall is a real change, not a new period.
#: Every other TOTAL sensor must match a reset rule in ``last_reset`` — a test
#: checks each one does (test_1432), so a new sensor cannot read None unseen.
NO_RESET_TOTAL_KEYS = frozenset({
    "lifetime_solar_yield_energy", "lifetime_total_savings",
    "lifetime_grid_cost", "lifetime_co2_avoided",
    "lifetime_trees_equivalent", "lifetime_ev_cost",
    "battery_cycles_estimated", "roi_annual_savings",
})

#: (#1436) TOTAL sensors that count one session and fall to 0 when the next
#: one starts. Their ``last_reset`` is the session's start, published with
#: the value from the same session record, so the two move in one cycle.
#: Each charger's own row (``charger_{cid}_session_energy``) has the same
#: rule: ``period_start_key``.
SESSION_SENSOR_STARTS = {
    "session_energy": "session_start",
    "session_cost": "session_start",
    "battery_session_energy": "battery_session_start",
    "battery_session_cost": "battery_session_start",
    "battery_session_savings": "battery_session_start",
}
_CHARGER_SESSION_ENERGY = re.compile(r"charger_(.+)_session_energy")

#: (#1438) TOTAL sensors whose period another module starts, at its own
#: moment. The power charge falls to the new month's charge when load
#: management books the month's first slot, near 00:15 on the 1st, not at
#: midnight; a midnight ``last_reset`` counted last month's charge again
#: under the new month and booked the fall as a minus. Its start is the
#: month that peak belongs to, published with it.
MODULE_PERIOD_SENSOR_STARTS = {
    "power_charge_cost": "power_charge_month_start",
}


def _local_zone():
    """The home's time zone: a start saved with no offset is local time."""
    from homeassistant.util import dt as dt_util
    return dt_util.get_default_time_zone()


def period_start_key(sensor_key: str) -> Optional[str]:
    """(#1432/#1436) The data key that says when the period ``sensor_key``
    counts began — a device's sunrise day, month or year, a session, or
    (#1438) a period another module starts — or None for a sensor with no
    such start."""
    if sensor_key in DEVICE_DAY_SENSOR_STARTS:
        return DEVICE_DAY_SENSOR_STARTS[sensor_key]
    if sensor_key in SESSION_SENSOR_STARTS:
        return SESSION_SENSOR_STARTS[sensor_key]
    if sensor_key in MODULE_PERIOD_SENSOR_STARTS:
        return MODULE_PERIOD_SENSOR_STARTS[sensor_key]
    found = _CHARGER_SESSION_ENERGY.fullmatch(sensor_key)
    if found:
        return f"charger_{found.group(1)}_session_start"
    return None


#: (#1432) TOTAL sensors that do fall but do not say when. The solar
#: forecasts are not counters at all: a forecast takes no state class in
#: Home Assistant, but dropping it ends their long-term statistics. Left
#: open (#1436, a decision); listed so the guard test knows them.
RESET_UNTOLD_TOTAL_KEYS = frozenset({
    "forecast_today_kwh", "forecast_tomorrow_kwh",
    "forecast_remaining_today_kwh",
})

#: Which calendar period a counter runs over, by a part of its key: the day
#: (from midnight), the month or the year. ``last_reset`` publishes the
#: period's start; (#1437) the guard against a step back uses the same rule,
#: so the hold always ends where Home Assistant starts a new period.
_DAY_KEY_PARTS = ("daily_", "flow_", "sem_daily_", "home_consumption_energy_daily")
_MONTH_KEY_PARTS = ("monthly_", "home_consumption_energy_monthly")
_YEAR_KEY_PARTS = ("yearly_",)


def calendar_kind(sensor_key: str) -> Optional[str]:
    """``"day"``, ``"month"`` or ``"year"`` for a counter that starts again
    each calendar period, else None."""
    for kind, parts in (("day", _DAY_KEY_PARTS), ("month", _MONTH_KEY_PARTS),
                        ("year", _YEAR_KEY_PARTS)):
        if any(part in sensor_key for part in parts):
            return kind
    return None


def calendar_start(kind: Optional[str], now: datetime) -> Optional[datetime]:
    """The start of the calendar period ``kind`` that ``now`` is in."""
    if kind == "day":
        return now.replace(hour=0, minute=0, second=0, microsecond=0)
    if kind == "month":
        return now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    if kind == "year":
        return now.replace(month=1, day=1, hour=0, minute=0, second=0, microsecond=0)
    return None

PARALLEL_UPDATES = 0  # Coordinator handles all updates


#: (#1399) HA refuses a state longer than this: the sensor reads "unknown"
#: and HA logs an ERROR on every cycle.
MAX_STATE_LEN = 255


def _fit_state(value: Any) -> Any:
    """(#1399) A text state HA will take: one longer than ``MAX_STATE_LEN``
    is cut and ends in "…". The full text stays in the attributes that carry
    it (``reason`` on the strategy sensor). Anything else passes as is."""
    if isinstance(value, str) and len(value) > MAX_STATE_LEN:
        return value[: MAX_STATE_LEN - 1] + "\u2026"
    return value


def _energy_plan_state(plan: Any) -> str:
    """(#638) Collapse tonight's plan to one verdict word.

    ``pending`` — the planner has not answered for tonight yet (before the
    night window, or still waiting on a not-ready world). ``idle`` — it
    answered "nothing needs the night", which is a real answer, not a gap.
    ``fits`` / ``yields`` — everything got its floor, or something did not.
    """
    if not isinstance(plan, dict):
        return "pending"
    if not plan.get("demands"):
        return "idle"
    return "fits" if plan.get("fits") else "yields"


# HA's recorder refuses to store a state whose attributes serialize above
# 16 KiB: it logs a warning and records NO attributes at all, so the plan
# would silently vanish from history. Stay under it with headroom.
# (#979) The budget has ONE source of truth — ``RECORDER_ATTR_BUDGET_BYTES``,
# the cap minus the attributes HA lays over ours — rather than a literal
# restating it here (class 46). Same 15 000 bytes as before: this number
# also decides what the LIVE state carries (``timeline_omitted``), so it
# must not move with a rounding rule.
_PLAN_ATTR_BUDGET_BYTES = RECORDER_ATTR_BUDGET_BYTES


def _whole_watts(value: Any) -> Any:
    """(#1282) A plan block's watts as the card shows them. Anything that
    is not a number passes through unchanged."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return value
    if not math.isfinite(value):
        return value
    return round(float(value), 0)


def _merge_plan_blocks(blocks: Any) -> List[Dict[str, Any]]:
    """(#638) Collapse a demand's back-to-back slot allocations into runs.

    The packer allocates per market slot, so a pump running four consecutive
    quarter-hours arrives as four blocks. The strip draws them as one bar
    regardless, and on a 15-minute curve those per-slot blocks are the single
    largest term in the payload — merging them is free to the card and is
    what keeps a normal 15-min night under the recorder's limit at all.

    ``price`` is dropped rather than carried: a merged run spans slots that
    may differ in price, and quoting one of them would be a lie. The per-slot
    prices stay on the ledger rows, and ``diagnose`` still has every original
    allocation with its own price.

    Grouping by demand id is load-bearing, not tidiness: the packer emits
    allocations SLOT-major (every demand for 05:00, then every demand for
    06:00), so a demand's own consecutive blocks are never neighbours in the
    list. Comparing each block only against the previous one merges nothing
    at all on real data — verified live on HA-TEST.
    """
    by_id: Dict[Any, List[Dict[str, Any]]] = {}
    for b in blocks or []:
        if not isinstance(b, dict):
            continue
        row = {
            "id": b.get("id"),
            "start": b.get("start"),
            "end": b.get("end"),
            # (#1282) the plan keeps exact watts for its gates; the card
            # shows whole watts, as it always has
            "power_w": _whole_watts(b.get("power_w")),
        }
        if b.get("late"):
            row["late"] = True      # (#1023) the top-up stays its own run
        if b.get("reason"):
            # (#1321) why this block is here — a run merges only blocks
            # with the same reason; params keep only what all of them share
            row["reason"] = b["reason"]
            if isinstance(b.get("reason_params"), dict) and b["reason_params"]:
                row["reason_params"] = dict(b["reason_params"])
        by_id.setdefault(b.get("id"), []).append(row)
    out: List[Dict[str, Any]] = []
    for rows in by_id.values():
        rows.sort(key=lambda r: str(r["start"]))
        run: List[Dict[str, Any]] = []
        for row in rows:
            prev = run[-1] if run else None
            if (prev and prev["power_w"] == row["power_w"]
                    and prev.get("late") == row.get("late")
                    and prev.get("reason") == row.get("reason")
                    and prev["end"] == row["start"]):
                prev["end"] = row["end"]
                if "reason_params" in prev:
                    mine = row.get("reason_params") or {}
                    shared = {k: v for k, v in prev["reason_params"].items()
                              if mine.get(k) == v}
                    if shared:
                        prev["reason_params"] = shared
                    else:
                        del prev["reason_params"]
                continue
            run.append(row)
        out.extend(run)
    return out


def _demand_rows(demands: Any, blocks: List[Dict[str, Any]]) -> List[Any]:
    """(#1321) Each demand names its own runs, ``[[start, end, watts], ...]``.

    One source for who runs when: a card that has to drop the blocks (a day
    on a quarter-hour market) still draws the real hours, and a gap between
    two runs stays a gap. The first-to-last span in ``why.params`` never did.
    """
    runs: Dict[Any, List[List[Any]]] = {}
    for b in blocks:
        runs.setdefault(b["id"], []).append([b["start"], b["end"], b["power_w"]])
    return [{**d, "runs": runs[d["id"]]}
            if isinstance(d, dict) and d.get("id") in runs else d
            for d in demands or []]


def _batt_runs(slots: Any) -> List[List[int]]:
    """(#1063) ``[[first, last], ...]`` — the slot indexes the plan marked
    ``batt`` (the battery covered the house), merged into runs."""
    runs: List[List[int]] = []
    for i, s in enumerate(slots or []):
        if not (isinstance(s, dict) and s.get("batt")):
            continue
        if runs and runs[-1][1] == i - 1:
            runs[-1][1] = i
        else:
            runs.append([i, i])
    return runs


def _plan_ends_at(slots: Any) -> Optional[str]:
    """(#1406) The plan's end: the latest slot end, as the plan wrote it.

    Sent on its own key so the size trim below never takes it. The Plan
    card's "Skip tonight" and "Start now" last until this time; with the
    slots trimmed away, the card had only a 12-hour guess. Latest by time,
    not by text: across a clock change the offsets differ. A row with no
    readable, zoned end is skipped; none at all gives None."""
    best: Optional[datetime] = None
    best_text: Optional[str] = None
    for row in slots if isinstance(slots, list) else []:
        if not isinstance(row, dict) or not isinstance(row.get("end"), str):
            continue
        try:
            at = datetime.fromisoformat(row["end"])
        except ValueError:
            continue
        if at.tzinfo is None:
            continue
        if best is None or at > best:
            best, best_text = at, row["end"]
    return best_text


def _zoned_span(row: Any) -> Optional[tuple]:
    """(#1408) A slot row's ``(start, end)`` as zoned times; None when it
    has no readable, zoned span."""
    if not isinstance(row, dict):
        return None
    try:
        s = datetime.fromisoformat(row.get("start"))
        e = datetime.fromisoformat(row.get("end"))
    except (TypeError, ValueError):
        return None
    if s.tzinfo is None or e.tzinfo is None or e <= s:
        return None
    return s, e


#: (#1408) A plan runs from now to the next night end, a day at most. More
#: than two days of hours means a row with a wrong date; the list must not grow.
_HOUSE_HOURS_MAX = 48
#: (#1408) The house profile changes once an hour, so a real plan has a few
#: runs. Past this many the runs are left out: the card spreads over whole
#: hours then, and the list cannot grow to kilobytes.
_HOUSE_RUNS_MAX = 24


def _house_grid_hours(slots: Any) -> Optional[Dict[str, Any]]:
    """(#1408) The house's own grid kWh per hour, read from the FULL slots.

    The Plan card's headline counts the house's grid kWh from now to the
    end of its chart. It read them from the slots. When the size trim
    drops the slots, the card had only the whole plan's total, past hours
    included: at 03:00 a plan made at 22:00 still counted the house from
    22:00. The trim sends this in their place.

    ``{"start", "kwh": [...], "runs": [[start, end], ...]}``: hour ``i``
    runs from ``start + i h`` to ``start + (i + 1) h``; ``start`` is the
    first slot's start on its whole hour, in its own offset. A slot that
    crosses an hour is split by time. ``runs`` say when the house draws
    (touching slots join), so the card spreads an hour's kWh over that
    part only: a draw from 02:15 is not drawn from 02:00. A row with no
    readable, zoned span is skipped; none at all gives None, and so does
    a span longer than ``_HOUSE_HOURS_MAX`` hours.
    """
    rows = []
    for row in slots if isinstance(slots, list) else []:
        span = _zoned_span(row)
        if span is None:
            continue
        try:
            w = float(row.get("home_grid_w") or 0.0)
        except (TypeError, ValueError):
            w = 0.0
        rows.append((span[0], span[1], w if math.isfinite(w) and w > 0 else 0.0,
                     row["start"], row["end"]))
    if not rows:
        return None
    rows.sort(key=lambda r: r[0])
    start = rows[0][0].replace(minute=0, second=0, microsecond=0)
    last = max(r[1] for r in rows)
    count = math.ceil((last - start).total_seconds() / 3600.0)
    if count > _HOUSE_HOURS_MAX:
        return None
    kwh = [0.0] * count
    runs: List[List[Any]] = []        # [start, end, start text, end text]
    for s, e, w, s_text, e_text in rows:
        if w <= 0:
            continue
        if runs and runs[-1][1] == s:
            runs[-1][1], runs[-1][3] = e, e_text
        elif not runs or s > runs[-1][1]:
            runs.append([s, e, s_text, e_text])
        elif e > runs[-1][1]:         # rows that overlap: one run to the later end
            runs[-1][1], runs[-1][3] = e, e_text
        at = s
        while at < e:
            i = int((at - start).total_seconds() // 3600)
            upto = min(e, start + timedelta(hours=i + 1))
            kwh[i] += w * (upto - at).total_seconds() / 3.6e6
            at = upto
    return {"start": start.isoformat(), "kwh": [round(k, 3) for k in kwh],
            "runs": ([[r[2], r[3]] for r in runs]
                     if len(runs) <= _HOUSE_RUNS_MAX else [])}


def _batt_times(slots: Any) -> List[List[str]]:
    """(#1408) ``[[start, end], ...]`` — where the plan has the battery cover
    the house, by time. ``batt_runs`` index the slots, so the trim that drops
    the slots sends this in their place."""
    rows = slots if isinstance(slots, list) else []
    out: List[List[str]] = []
    for first, last in _batt_runs(rows):
        s, e = rows[first].get("start"), rows[last].get("end")
        if isinstance(s, str) and isinstance(e, str):
            out.append([s, e])
    return out


def _energy_plan_attrs(
    plan: Any, extra: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """(#638) Project tonight's stashed plan into entity attributes.

    ``extra`` is for the payloads that ride on the SAME state but do not
    come from the plan — ``tomorrow``, the #755 ``review``. They belong
    here rather than at the call site because the byte budget below is
    the whole point of this function: the recorder weighs the finished
    state, not the part of it this projection happened to build, and a
    trim computed before the last two writers is a trim that does not
    trim (#758). One place adds, one place counts.

    Three things are deliberately not copied wholesale:

    * ``summary`` / ``allocations`` — log prose. The logs quote it and the
      ``diagnose`` payload carries it; the card reads the structured rows.
    * the ledger's ``home_w`` and ``soc_kwh`` columns — the strip does not
      draw them, and they are most of what pushes a 15-minute price curve
      over a long winter night past the recorder's limit.
    * per-slot allocations — merged into runs, see ``_merge_plan_blocks``.

    If the projection is *still* too large (a 15-min curve × a large fleet),
    the timeline is dropped rather than the whole payload: the card falls
    back to the per-demand list and says the chart was omitted. A visibly
    reduced card beats an entity whose attributes disappear from history.
    """
    if not isinstance(plan, dict):
        # Daytime: no plan to project, but the review still has to reach the
        # card — it is the record of LAST night, not of tonight's.
        return {k: v for k, v in (extra or {}).items() if v}
    merged_blocks = _merge_plan_blocks(plan.get("blocks"))
    attrs: Dict[str, Any] = {
        "computed_at": plan.get("computed_at"),
        # (#1406) read from the FULL slots, before any trim below; no trim
        # step touches it, so the card always knows when the plan ends
        "ends_at": _plan_ends_at(plan.get("slots")),
        "fits": plan.get("fits"),
        "total_cost": plan.get("total_cost"),
        # (#1325) the parts of total_cost: placed demands and the house's
        # own grid draw (kwh, cost, reason when the cost is unknown).
        "device_cost": plan.get("device_cost"),
        "house_grid": plan.get("house_grid"),
        # (#1321) the same grid energy bought now, and what waiting saves;
        # absent when a price is unknown (see coordinator ``_cost_keys``)
        **({"cost_if_now": plan["cost_if_now"], "saved": plan["saved"]}
           if plan.get("saved") is not None
           and plan.get("cost_if_now") is not None else {}),
        "takeover": plan.get("takeover"),
        "demands": plan.get("demands") or [],
        "slots": [{
            "start": s.get("start"), "end": s.get("end"),
            # (#1390) what a grid kWh costs in the slot: the price lane draws
            # it. A sun slot's own ``price`` is the feed-in rate the sun
            # earns, so it sends its ``buy`` (None: not known) instead. Same
            # bytes as a grid slot; the card has no other use for it.
            "price": s.get("buy") if s.get("sun") else s.get("price"),
            # PRICE-ASK: a field name of the published slot, not a level
            "cheap": s.get("cheap"),
            "home_grid_w": s.get("home_grid_w"),
            # (#1085) only when the slot has a reading: no key, no bytes
            **({"co2": s["co2"]} if s.get("co2") is not None else {}),
        } for s in (plan.get("slots") or [])],
        # (#1063) Where the plan drew the battery for the house, as
        # inclusive index runs over ``slots``. A flag per slot cost 14
        # bytes each and pushed a 15-minute day past the budget; the
        # battery covers one or two stretches, so runs cost a few bytes.
        # None for a plan stamped before #1063 (no ``has_battery``): it
        # never marked a slot, and the card then keeps its old drawing.
        "batt_runs": (_batt_runs(plan.get("slots"))
                      if "has_battery" in plan else None),
        "blocks": merged_blocks,
        # A string here means the battery figures behind this plan came from
        # a SUBSET of the fleet (#638 finding #3) — the card says so rather
        # than presenting a degraded plan as a healthy one.
        "battery_fleet_partial": plan.get("battery_fleet_partial"),
        # (#1063) False on a home with no battery — the card drops the
        # battery icon and the hand-over time. None (a stash from before
        # #1063) keeps the card's old drawing.
        "has_battery": plan.get("has_battery"),
        # (#1358) the floor the night plan drew the battery down to, and
        # whether it is SEM's reserve or the inverter's own end of discharge
        "battery_floor_pct": plan.get("battery_floor_pct"),
        "battery_floor_source": plan.get("battery_floor_source"),
        # (#638 G4) True while the actuation switch is on — the plan's
        # blocks feed the night signals; the card swaps its shadow chip.
        "actuation": bool(plan.get("actuation", False)),
        # (night 3, finding 3) "initial" vs "ask changed" — a re-stamped
        # night is distinguishable from the first answer on the entity,
        # not only in container logs (which rotate too fast for evidence).
        "replan_cause": plan.get("replan_cause"),
        # (08-08) the idle answer's why — the card shows it so a quiet
        # plan reads as an answer, never as a disappearance.
        "why": plan.get("why"),
        # (#638 C7) what will NOT be done and why — the card's
        # "not scheduled tonight" list, machine keys the card translates.
        "not_scheduled": plan.get("not_scheduled") or [],
        # (#638 C7) the quiet face's machine codes → translated sentences.
        "why_codes": plan.get("why_codes") or [],
        # (#638 C7) per-demand plan-vs-reactive attribution, live.
        "coverage": plan.get("coverage") or {},
        # (#1081) plain words for a device the plan holds no ask from
        "coverage_why": plan.get("coverage_why") or {},
        # (#638, the last string) the shadow arbitrage advisor's verdict
        # with its numbers — the morning plan-vs-Sankey audit reads it
        # here. Small by construction (a few blocks at most).
        "arbitrage": plan.get("arbitrage"),
        # (#1321) the battery when tonight's plan ends {kwh, pct, at}, and
        # the floor the plan drew it to — the Plan card's "Expected" tile
        "battery_end": plan.get("battery_end"),
    }
    # (#1081) Diagnose: what heat costs per slot, per device. Only when a
    # device has a COP shape or the pre-heat tick; read by no decision.
    if plan.get("heat_cost"):
        attrs["heat_cost"] = plan["heat_cost"]
    for key, value in (extra or {}).items():
        if value:
            attrs[key] = value
    def _too_big() -> bool:
        try:
            return len(json.dumps(attrs, default=str)) > _PLAN_ATTR_BUDGET_BYTES
        except (TypeError, ValueError):  # pragma: no cover — defensive
            return True

    # (#1081) Diagnose goes first: a table is never worth the timeline.
    if "heat_cost" in attrs and _too_big():
        attrs.pop("heat_cost")
        attrs["heat_cost_omitted"] = True
    if _too_big():
        # (#1321) the slots are the bulk; the merged blocks are a few rows and
        # carry who takes energy and when. Keep them: without them the card
        # drew a chart with nothing planned beside a list that had windows.
        attrs["slots"] = []
        attrs["batt_runs"] = []
        attrs["timeline_omitted"] = True
        # (#1408) what the card read from the slots goes on its own keys,
        # read from the FULL slots: the house's grid kWh per hour, and
        # where the battery covers the house. A few hundred bytes for the
        # many thousand the slots took; no trim step below drops them.
        attrs["house_grid_hours"] = _house_grid_hours(plan.get("slots"))
        attrs["batt_times"] = (_batt_times(plan.get("slots"))
                               if "has_battery" in plan else None)
        if _too_big():
            # (#1321) the blocks go; each demand's own runs say the same in
            # fewer bytes, so a gap between two runs stays a gap. Never both:
            # runs beside the blocks pushed a normal quarter-hour day over.
            attrs["blocks"] = []
            attrs["demands"] = _demand_rows(attrs["demands"], merged_blocks)
        # Still too big: drop the runs of the demand with the most runs
        # first, so a car's two hours survive a load that cycles all day.
        while _too_big():
            with_runs = [dem for dem in attrs["demands"]
                         if isinstance(dem, dict) and dem.get("runs")]
            if not with_runs:
                break
            longest = max(with_runs, key=lambda dem: len(dem["runs"]))
            attrs["demands"] = [
                {k: v for k, v in dem.items() if k != "runs"} if dem is longest else dem
                for dem in attrs["demands"]]
    # (#758) The timeline is the biggest term, but it is not the only one,
    # and going over means the recorder keeps NOTHING. If dropping it was
    # not enough, drop what rode along and say so — the plan itself is what
    # this entity is for.
    if extra and _too_big():
        for key in extra:
            attrs.pop(key, None)
        attrs["extras_omitted"] = True
    return attrs


def _phase_guard_current_description(*, key: str) -> SensorEntityDescription:
    """Create one translated read-only phase-current diagnostic.

    Disabled by default: these only carry data once the phase guard is
    configured, and registering 12 permanently-unavailable entities on
    every unconfigured install is registry churn (repo pattern for
    rarely-used diagnostics)."""
    return SensorEntityDescription(
        key=key,
        device_class=SensorDeviceClass.CURRENT,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        entity_category=EntityCategory.DIAGNOSTIC,
        suggested_display_precision=2,
        entity_registry_enabled_default=False,
    )


SENSOR_TYPES = [

    # ============================================================================
    # CORE REAL-TIME POWER MEASUREMENTS
    # ============================================================================
    # These sensors provide instantaneous power readings and are the foundation
    # of the Solar Energy Management system.
    # 
    # Hardware Requirements:
    #   - Solar inverter (Huawei Solar or compatible)
    # ============================================================================

    SensorEntityDescription(
        key="solar_power",
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfPower.WATT,
        suggested_display_precision=0,
    ),
    SensorEntityDescription(
        key="home_consumption_power",
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfPower.WATT,
        suggested_display_precision=0,
    ),
    # (#891) Only when a house sensor is named — see ``install_modules``.
    # What the inverter says the house is drawing, beside SEM's own figure,
    # and what the two differ by. SEM's number is unchanged and still the
    # one every decision uses: these are for the person comparing two
    # dashboards, which was the complaint.
    SensorEntityDescription(
        key="house_meter_power",
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfPower.WATT,
        suggested_display_precision=0,
    ),
    SensorEntityDescription(
        key="house_meter_gap",
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfPower.WATT,
        suggested_display_precision=0,
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:scale-balance",
    ),
    SensorEntityDescription(
        key="grid_power",
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfPower.WATT,
        suggested_display_precision=0,
    ),
    SensorEntityDescription(
        key="grid_active_power",
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfPower.WATT,
        suggested_display_precision=0,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SensorEntityDescription(
        key="grid_import_power",
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfPower.WATT,
        suggested_display_precision=0,
    ),
    SensorEntityDescription(
        key="grid_export_power",
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfPower.WATT,
        suggested_display_precision=0,
    ),
    SensorEntityDescription(
        key="battery_power",
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfPower.WATT,
        suggested_display_precision=0,
    ),
    SensorEntityDescription(
        key="battery_charge_power",
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfPower.WATT,
        suggested_display_precision=0,
    ),
    SensorEntityDescription(
        key="battery_discharge_power",
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfPower.WATT,
        suggested_display_precision=0,
    ),
    SensorEntityDescription(
        key="ev_power",
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfPower.WATT,
        suggested_display_precision=0,
    ),
    # Removed: ev_charging_power — duplicate of ev_power
    SensorEntityDescription(
        key="available_power",
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfPower.WATT,
        suggested_display_precision=0,
    ),

    # ============================================================================
    # BATTERY STATUS & MONITORING
    # ============================================================================
    # Comprehensive battery health, status, and performance metrics.
    # 
    # Hardware Requirements:
    #   - Battery storage system (e.g., Huawei LUNA2000)
    # ============================================================================

    SensorEntityDescription(
        key="battery_soc",
        device_class=SensorDeviceClass.BATTERY,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=PERCENTAGE,
        suggested_display_precision=1,
    ),
    SensorEntityDescription(
        key="battery_status",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SensorEntityDescription(
        key="battery_temperature",
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
    ),
    SensorEntityDescription(
        key="inverter_temperature",
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
    ),
    SensorEntityDescription(
        key="battery_cycles_estimated",
        state_class=SensorStateClass.TOTAL,
        suggested_display_precision=1,
        icon="mdi:battery-sync",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SensorEntityDescription(
        key="battery_health_score",
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=PERCENTAGE,
        suggested_display_precision=1,
        icon="mdi:battery-heart-variant",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),

    # ============================================================================
    # EV CHARGING CONTROL & STATUS
    # ============================================================================
    # EV charger control parameters and charging session tracking.
    # 
    # Hardware Requirements:
    #   - EV wallbox (e.g., KEBA P30 c-series)
    # ============================================================================

    SensorEntityDescription(
        key="calculated_current",
        device_class=SensorDeviceClass.CURRENT,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
    ),
    # Removed: ev_max_current, ev_max_current_available — duplicates of calculated_current
    # Removed: EV session/total energy - not useful (session resets on plug, total tracked by Energy Dashboard)

    # ============================================================================
    # CHARGING STATE & AUTOMATION STATUS
    # ============================================================================
    # System automation states, charging modes, and decision tracking.
    # These sensors reflect the current operational mode and automation decisions.
    # ============================================================================

    SensorEntityDescription(
        key="charging_state",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SensorEntityDescription(
        key="grid_status",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SensorEntityDescription(
        key="solar_charging_status",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SensorEntityDescription(
        key="night_charging_status",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    # (#638) The joint energy planner's verdict for tonight. SHADOW: this
    # reports what the planner WOULD do — nothing here actuates. State is a
    # stable key (``fits``/``yields``/``idle``/``pending``) so the card and
    # the tests can branch on it; the plan itself rides as attributes.
    SensorEntityDescription(
        key="energy_plan",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SensorEntityDescription(
        key="battery_priority_status",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SensorEntityDescription(
        key="charging_strategy",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    # Removed: solar_optimization_status — just checks solar_power > 50, no real logic
    # Removed: grid_management_status — duplicate of grid_status
    # Removed: Debug sensors (use load_management_status instead)
    # automation_decision_reason, controlled_tariff_status
    # Removed: Energy Source Debug Sensors (redundant, use HA Energy Dashboard)
    # energy_source_solar_status, energy_source_home_status, energy_source_grid_import_status
    # energy_source_grid_export_status, energy_source_battery_charge_status, energy_source_battery_discharge_status
    # energy_system_health

    # ============================================================================
    # DAILY ENERGY TOTALS
    # ============================================================================
    # Today's cumulative energy measurements (reset at midnight 00:00).
    # 
    # State Class: TOTAL (with last_reset at midnight)
    # ============================================================================

    SensorEntityDescription(
        key="daily_solar_energy",
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
    ),
    # Removed: Redundant solar yield sensors (use daily_solar_energy instead)
    # daily_solar_yield_energy, daily_solar_yield_efficiency_adjusted_energy
    SensorEntityDescription(
        key="daily_home_energy",
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
    ),
    # (#825) home + EV. This is the one that matches HA's Energy
    # Dashboard "Home" figure; ``daily_home_energy`` above excludes the
    # car on purpose. Two reporters lost weeks to comparing the wrong
    # pair, so both now exist and both say what they include.
    SensorEntityDescription(
        key="daily_total_consumption",
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
    ),
    SensorEntityDescription(
        key="daily_grid_import_energy",
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
    ),
    SensorEntityDescription(
        key="daily_grid_export_energy",
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
    ),
    # (#871, arc #921) What a hostile meter cost today. Both stay at 0.0 on a
    # fixed feed-in tariff, which is every install until someone opts into spot.
    SensorEntityDescription(
        key="daily_grid_export_negative_kwh",
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SensorEntityDescription(
        key="daily_grid_export_negative_cost",
        state_class=SensorStateClass.TOTAL,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    # (#955) the export guard's state: idle | holding | engaged | releasing | refused
    SensorEntityDescription(
        key="export_guard_state",
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:transmission-tower-off",
    ),
    SensorEntityDescription(
        key="daily_battery_charge_energy",
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
    ),
    SensorEntityDescription(
        key="daily_battery_discharge_energy",
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
    ),
    # (#770) The charge, split by origin. One number for free roof energy and
    # bought valley energy is what made savings and ROI credit a grid-charged
    # kWh with the full import price it never earned — and the joint planner
    # made grid charging the norm, not the exception.
    SensorEntityDescription(
        key="daily_battery_charge_solar",
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
    ),
    SensorEntityDescription(
        key="daily_battery_charge_grid",
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
    ),
    SensorEntityDescription(
        key="daily_battery_grid_cost",
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement="CHF",  # replaced by hass.config.currency
        suggested_display_precision=2,
    ),
    # What is IN the battery right now, not what went in today — the figure
    # autarky needs, because a grid-charged discharge is grid supply that was
    # merely time-shifted.
    SensorEntityDescription(
        key="battery_stored_grid_share",
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=PERCENTAGE,
        suggested_display_precision=1,
    ),
    # (#773) The audited residual: home minus every controlled load SEM can
    # see. The house SEM does NOT touch — and therefore the row whose drift
    # is a free sensor-health check. Both may go NEGATIVE: that is the
    # diagnostic's sharpest finding (a double-count or sign error), so no
    # clamp and no non-negative device_class assumptions beyond what HA's
    # POWER/ENERGY classes already allow.
    SensorEntityDescription(
        key="true_baseload_power",
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfPower.WATT,
        suggested_display_precision=0,
    ),
    SensorEntityDescription(
        key="daily_true_baseload_energy",
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        suggested_display_precision=1,
    ),
    SensorEntityDescription(
        key="daily_ev_energy",
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
    ),
    # Removed: Redundant (use daily_home_energy instead)
    # daily_home_consumption_actual_energy

    # ============================================================================
    # MONTHLY ENERGY TOTALS
    # ============================================================================
    # This month's cumulative energy measurements (reset on 1st of month).
    # 
    # State Class: TOTAL (with last_reset at first of month)
    # ============================================================================

    SensorEntityDescription(
        key="monthly_solar_yield_energy",
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
    ),
    SensorEntityDescription(
        key="monthly_grid_import_energy",
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
    ),
    SensorEntityDescription(
        key="monthly_grid_export_energy",
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
    ),
    SensorEntityDescription(
        key="monthly_battery_charge_energy",
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
    ),
    SensorEntityDescription(
        key="monthly_battery_discharge_energy",
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
    ),
    SensorEntityDescription(
        key="monthly_home_consumption_energy",
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
    ),
    # #666 — the last of its label-registry siblings to get an entity. The
    # monthly EV accumulator was always written and ``consts/labels.py``
    # always declared ``monthly_ev_consumption``; only this was missing.
    SensorEntityDescription(
        key="monthly_ev_consumption_energy",
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
    ),
    # Removed: Redundant (use monthly_home_consumption_energy instead)
    # monthly_home_consumption_actual_energy

    # ============================================================================
    # YEARLY ENERGY TOTALS (reset on Jan 1)
    # ============================================================================
    SensorEntityDescription(
        key="yearly_solar_yield_energy",
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        suggested_display_precision=1,
    ),
    SensorEntityDescription(
        # #573 — lifetime solar production; seeded from and reconciled against
        # the inverter's own energy counter, so it matches TotalActiveProduction
        # / Gesamtenergieertrag. state_class TOTAL (not TOTAL_INCREASING) to match
        # the sibling monthly/yearly solar-yield sensors and to tolerate the rare
        # one-time #551 downward self-heal re-seed (Wh-as-kWh correction) without
        # tripping HA's "total_increasing went backwards" warning.
        key="lifetime_solar_yield_energy",
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        suggested_display_precision=1,
        icon="mdi:solar-power-variant",
    ),
    SensorEntityDescription(
        key="yearly_grid_import_energy",
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        suggested_display_precision=1,
    ),
    SensorEntityDescription(
        key="yearly_grid_export_energy",
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        suggested_display_precision=1,
    ),
    SensorEntityDescription(
        key="yearly_battery_charge_energy",
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        suggested_display_precision=1,
    ),
    SensorEntityDescription(
        key="yearly_battery_discharge_energy",
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        suggested_display_precision=1,
    ),
    SensorEntityDescription(
        key="yearly_home_consumption_energy",
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        suggested_display_precision=1,
    ),
    SensorEntityDescription(
        key="yearly_ev_energy",
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        suggested_display_precision=1,
    ),

    # ============================================================================
    # YEARLY COSTS
    # ============================================================================
    SensorEntityDescription(
        key="yearly_costs",
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement="CHF",
        suggested_display_precision=2,
    ),
    SensorEntityDescription(
        key="yearly_savings",
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement="CHF",
        suggested_display_precision=2,
    ),
    SensorEntityDescription(
        key="yearly_battery_savings",
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement="CHF",
        suggested_display_precision=2,
    ),
    SensorEntityDescription(
        key="yearly_export_revenue",
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement="CHF",
        suggested_display_precision=2,
    ),
    # (#1077) What a kWh is worth, once tax, VAT and a feed-in fee make a
    # bought and a sold kWh different money. Created only when a value
    # field is set (install_modules: VALUE_TARIFF).
    SensorEntityDescription(
        key="daily_self_consumption_value",
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement="CHF",
        suggested_display_precision=2,
    ),
    SensorEntityDescription(
        key="yearly_self_consumption_value",
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement="CHF",
        suggested_display_precision=2,
    ),
    SensorEntityDescription(
        key="daily_export_value",
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement="CHF",
        suggested_display_precision=2,
    ),
    SensorEntityDescription(
        key="yearly_export_value",
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement="CHF",
        suggested_display_precision=2,
    ),
    SensorEntityDescription(
        key="daily_feed_in_fees",
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement="CHF",
        suggested_display_precision=2,
    ),
    SensorEntityDescription(
        key="yearly_feed_in_fees",
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement="CHF",
        suggested_display_precision=2,
    ),
    SensorEntityDescription(
        key="yearly_net_cost",
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement="CHF",
        suggested_display_precision=2,
    ),

    # ============================================================================
    # ROI
    # ============================================================================
    SensorEntityDescription(
        key="lifetime_total_savings",
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement="CHF",
        icon="mdi:cash-check",
        suggested_display_precision=0,
    ),
    SensorEntityDescription(
        key="lifetime_grid_cost",
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement="CHF",
        icon="mdi:cash-minus",
        suggested_display_precision=0,
    ),
    SensorEntityDescription(
        key="roi_percentage",
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement="%",
        icon="mdi:chart-line",
        suggested_display_precision=1,
    ),
    SensorEntityDescription(
        key="roi_payback_years",
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement="years",
        icon="mdi:calendar-clock",
        suggested_display_precision=1,
    ),
    SensorEntityDescription(
        key="roi_annual_savings",
        device_class=SensorDeviceClass.MONETARY,
        # (#646) monetary permits only state_class None/TOTAL — MEASUREMENT
        # was invalid and broke long-term statistics.
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement="CHF",
        icon="mdi:cash-fast",
        suggested_display_precision=0,
    ),

    # ============================================================================
    # FORECAST ACCURACY
    # ============================================================================
    # (#544) forecast_accuracy_today / forecast_accuracy_7d removed — dead
    # (written by forecast_tracker, read by no card/decision).
    SensorEntityDescription(
        key="forecast_correction_factor",
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:tune-vertical",
        suggested_display_precision=2,
    ),
    # (#544) forecast_deviation_kwh removed — dead.
    SensorEntityDescription(
        key="forecast_corrected_today",
        # (#646) no ENERGY device_class — this is a *prediction* that moves
        # up and down, not measured energy accumulation; energy permits only
        # TOTAL/TOTAL_INCREASING, so the pairing was invalid.
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        icon="mdi:crystal-ball",
        suggested_display_precision=1,
    ),
    # (#544) forecast_corrected_tomorrow removed — dead.
    SensorEntityDescription(
        key="forecast_history_days",
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:calendar-clock",
    ),

    # ============================================================================
    # ENVIRONMENTAL IMPACT
    # ============================================================================
    SensorEntityDescription(
        key="daily_co2_avoided",
        device_class=SensorDeviceClass.WEIGHT,
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement="kg",
        icon="mdi:molecule-co2",
        suggested_display_precision=2,
    ),
    SensorEntityDescription(
        key="yearly_co2_avoided",
        device_class=SensorDeviceClass.WEIGHT,
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement="kg",
        icon="mdi:molecule-co2",
        suggested_display_precision=1,
    ),
    SensorEntityDescription(
        key="yearly_trees_equivalent",
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement="trees",
        icon="mdi:tree",
        suggested_display_precision=1,
    ),
    SensorEntityDescription(
        key="lifetime_co2_avoided",
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement="kg",
        icon="mdi:molecule-co2",
        suggested_display_precision=0,
    ),
    SensorEntityDescription(
        key="lifetime_trees_equivalent",
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement="trees",
        icon="mdi:forest",
        suggested_display_precision=1,
    ),

    # ============================================================================
    # REAL-TIME POWER FLOWS
    # ============================================================================
    # Instantaneous power flows between system components.
    # These are calculated values showing current power distribution.
    # Used for Power Flow cards and real-time visualizations.
    # ============================================================================

    SensorEntityDescription(
        key="flow_solar_to_home_power",
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfPower.WATT,
        suggested_display_precision=0,
    ),
    SensorEntityDescription(
        key="flow_solar_to_battery_power",
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfPower.WATT,
        suggested_display_precision=0,
    ),
    SensorEntityDescription(
        key="flow_solar_to_grid_power",
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfPower.WATT,
        suggested_display_precision=0,
    ),
    SensorEntityDescription(
        key="flow_solar_to_ev_power",
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfPower.WATT,
        suggested_display_precision=0,
    ),
    SensorEntityDescription(
        key="flow_battery_to_home_power",
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfPower.WATT,
        suggested_display_precision=0,
    ),
    # (#776) Exported battery energy — force_discharge / the arbitrage
    # sell. Doubles as the compliance witness for installs whose grid
    # contract prohibits selling stored energy: it must read 0 there.
    SensorEntityDescription(
        key="flow_battery_to_grid_power",
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfPower.WATT,
        suggested_display_precision=0,
    ),
    SensorEntityDescription(
        key="flow_battery_to_ev_power",
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfPower.WATT,
        suggested_display_precision=0,
    ),
    SensorEntityDescription(
        key="flow_grid_to_home_power",
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfPower.WATT,
        suggested_display_precision=0,
    ),
    SensorEntityDescription(
        key="flow_grid_to_ev_power",
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfPower.WATT,
        suggested_display_precision=0,
    ),
    SensorEntityDescription(
        key="flow_grid_to_battery_power",
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfPower.WATT,
        suggested_display_precision=0,
    ),

    # ============================================================================
    # ENERGY FLOW TOTALS (FOR SANKEY CHARTS)
    # ============================================================================
    # Cumulative energy flows between components.
    # These are TOTAL sensors that track energy flows over time.
    # 
    # Primary use: Sankey Chart visualization in Energy Dashboard
    # State Class: TOTAL (reset daily at midnight)
    # ============================================================================

    SensorEntityDescription(
        key="flow_solar_to_home_energy",
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
    ),
    SensorEntityDescription(
        key="flow_solar_to_ev_energy",
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
    ),
    SensorEntityDescription(
        key="flow_solar_to_battery_energy",
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
    ),
    SensorEntityDescription(
        key="flow_solar_to_grid_energy",
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
    ),
    SensorEntityDescription(
        key="flow_grid_to_home_energy",
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
    ),
    SensorEntityDescription(
        key="flow_grid_to_ev_energy",
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
    ),
    SensorEntityDescription(
        key="flow_grid_to_battery_energy",
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
    ),
    SensorEntityDescription(
        key="flow_battery_to_home_energy",
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
    ),
    SensorEntityDescription(
        key="flow_battery_to_ev_energy",
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
    ),
    SensorEntityDescription(
        key="flow_battery_to_grid_energy",
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
    ),

    # ============================================================================
    # PERFORMANCE & EFFICIENCY METRICS
    # ============================================================================
    # System performance indicators and efficiency calculations.
    # These provide insights into system optimization and energy usage patterns.
    # ============================================================================

    SensorEntityDescription(
        key="self_consumption_rate",
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=PERCENTAGE,
        suggested_display_precision=1,
    ),
    # Removed: Redundant (duplicate of self_consumption_rate)
    # self_consumption_rate_daily, grid_self_consumption
    SensorEntityDescription(
        key="autarky_rate",
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=PERCENTAGE,
        suggested_display_precision=1,
    ),
    # Removed: Redundant efficiency sensors (keep self_consumption_rate, autarky_rate)
    # autarky_rate_daily, solar_utilization, solar_efficiency, performance_ratio (hardcoded)
    # power_flow_efficiency, inverter_efficiency, inverter_load_ratio

    # ============================================================================
    # FINANCIAL TRACKING
    # ============================================================================
    # Cost calculations, savings tracking, and financial metrics.
    # 
    # Currency: Dynamically set from Home Assistant configuration
    # ============================================================================

    SensorEntityDescription(
        key="daily_savings",
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement="CHF",
    ),
    SensorEntityDescription(
        key="daily_battery_savings",
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement="CHF",
    ),
    SensorEntityDescription(
        key="daily_costs",
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement="CHF",
    ),
    SensorEntityDescription(
        key="daily_export_revenue",
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement="CHF",
    ),
    SensorEntityDescription(
        key="daily_net_cost",
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement="CHF",
    ),
    SensorEntityDescription(
        key="monthly_savings",
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement="CHF",
    ),
    SensorEntityDescription(
        key="monthly_battery_savings",
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement="CHF",
    ),
    SensorEntityDescription(
        key="monthly_costs",
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement="CHF",
    ),
    SensorEntityDescription(
        key="monthly_export_revenue",
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement="CHF",
    ),
    SensorEntityDescription(
        key="monthly_net_cost",
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement="CHF",
    ),
    # Removed: battery_discharge_value — duplicate of daily_battery_savings
    SensorEntityDescription(
        key="power_charge_cost",
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement="CHF",
    ),
    # (#1081 Slice A) what one kWh of HEAT costs right now — price / COP,
    # not the raw electricity price. "CHF/kWh" is a label, not an HA
    # device_class unit (MONETARY only accepts a bare currency code);
    # the real currency is set at runtime below.
    SensorEntityDescription(
        key="heat_pump_cost_of_heat",
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement="CHF/kWh",
    ),
    # Removed: Debug sensors not needed
    # daily_cost_data_source, monthly_cost_data_source

    # ============================================================================
    # PEAK LOAD MANAGEMENT
    # ============================================================================
    # 15-minute consecutive peak load tracking and demand management.
    # 
    # Hardware Requirements:
    #   - Smart meter with 15-minute interval measurements
    # 
    # Primary use: Demand charge cost optimization
    # ============================================================================

    SensorEntityDescription(
        key="consecutive_peak_15min",
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfPower.KILO_WATT,
    ),
    SensorEntityDescription(
        key="monthly_consecutive_peak",
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfPower.KILO_WATT,
    ),
    SensorEntityDescription(
        key="current_vs_peak_percentage",
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=PERCENTAGE,
        suggested_display_precision=1,
    ),
    SensorEntityDescription(
        key="target_peak_limit",
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfPower.KILO_WATT,
    ),
    SensorEntityDescription(
        key="peak_margin",
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfPower.KILO_WATT,
    ),
    SensorEntityDescription(
        key="load_management_status",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SensorEntityDescription(
        key="load_management_recommendation",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SensorEntityDescription(
        key="loads_currently_shed",
    ),
    SensorEntityDescription(
        key="available_load_reduction",
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfPower.KILO_WATT,
    ),
    SensorEntityDescription(
        key="controllable_devices_count",
        state_class=SensorStateClass.MEASUREMENT,
    ),

    # Removed: GRID QUALITY & LOAD BALANCER - Hardware sensors not populated
    # power_factor, grid_frequency, load_balancer_l1, load_balancer_l2, load_balancer_l3, load_balancer_total

    # Removed: SYSTEM DIAGNOSTICS & DATA QUALITY - use HA native diagnostics
    # energy_tracking_mode, energy_data_quality, home_consumption_energy_daily_source
    # home_consumption_energy_monthly_source, energy_balance_check, last_update

    # ============================================================================
    # SURPLUS CONTROLLER (Phase 0)
    # ============================================================================

    SensorEntityDescription(
        key="surplus_total_w",
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfPower.WATT,
        suggested_display_precision=0,
    ),
    SensorEntityDescription(
        key="surplus_distributable_w",
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfPower.WATT,
        suggested_display_precision=0,
    ),
    SensorEntityDescription(
        key="surplus_allocated_w",
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfPower.WATT,
        suggested_display_precision=0,
    ),
    SensorEntityDescription(
        key="surplus_unallocated_w",
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfPower.WATT,
        suggested_display_precision=0,
    ),
    SensorEntityDescription(
        key="surplus_active_devices",
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="surplus_total_devices",
        state_class=SensorStateClass.MEASUREMENT,
    ),

    # ============================================================================
    # SOLAR FORECAST (Phase 0.3)
    # ============================================================================

    SensorEntityDescription(
        key="forecast_today_kwh",
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
    ),
    SensorEntityDescription(
        key="forecast_tomorrow_kwh",
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
    ),
    SensorEntityDescription(
        key="forecast_remaining_today_kwh",
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
    ),
    # (#575) forecast_power_now_w restored — the "Forecast vs Actual" dashboard
    # chart is its consumer again (regressed to a no-op in the LitElement
    # migration, then removed as "dead" by #544). forecast_power_next_hour_w
    # stays removed — still an orphan with no consumer.
    SensorEntityDescription(
        key="forecast_power_now_w",
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfPower.WATT,
        suggested_display_precision=0,
    ),
    SensorEntityDescription(
        key="forecast_peak_power_today_w",
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfPower.WATT,
        suggested_display_precision=0,
    ),
    SensorEntityDescription(
        key="forecast_peak_time_today",
    ),
    SensorEntityDescription(
        key="best_surplus_window",
    ),
    SensorEntityDescription(
        key="forecast_surplus_kwh",
        # (#646 sweep) no ENERGY device_class — a forecast fluctuates; the
        # energy+MEASUREMENT pairing was invalid (4th sibling, found by the
        # whole-table guard).
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
    ),
    # (#778 phase 1) Planning evidence — measured, driving nothing. Diagnostic
    # and slow-moving by nature (capacity shifts over weeks, trust over days),
    # so they add no recorder churn (#829).
    # (#778) The budget. Two entities, not seven — the supporting numbers ride
    # as attributes of the headline one (#830: every control and every entity
    # has to earn its place). Both are daily-moving, so no recorder churn.
    SensorEntityDescription(
        key="battery_spendable_kwh",
        native_unit_of_measurement="kWh",
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:battery-arrow-up-outline",
        entity_category=EntityCategory.DIAGNOSTIC,
        suggested_display_precision=1,
    ),
    # (#820) charge pacing — state is the cap in W (unknown while idle);
    # attributes carry reason/action/full_at. Daily-moving, no recorder churn.
    # State is the ACTION token (idle/wrote/held/restored/observer, and
    # #949's no_limit_entity/limit_unreadable, #820's write_refused, #1497's
    # release_refused) — never
    # None once evaluated, so the sensor is never `unavailable` and its
    # reason stays readable. The cap rides the attributes. (26.08: as a W
    # value it went unavailable whenever the cap was None — which is most
    # of the time by design — and HA hides attributes of an unavailable
    # entity, so the reason vanished exactly when it mattered.)
    SensorEntityDescription(
        key="battery_charge_pacing",
        icon="mdi:speedometer-slow",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SensorEntityDescription(
        key="battery_dynamic_floor_pct",
        native_unit_of_measurement="%",
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:battery-lock-open",
        entity_category=EntityCategory.DIAGNOSTIC,
        suggested_display_precision=0,
    ),
    SensorEntityDescription(
        key="battery_measured_capacity_kwh",
        native_unit_of_measurement="kWh",
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:battery-heart-variant",
        entity_category=EntityCategory.DIAGNOSTIC,
        suggested_display_precision=1,
    ),
    SensorEntityDescription(
        key="battery_capacity_drift_pct",
        native_unit_of_measurement="%",
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:battery-alert-variant-outline",
        entity_category=EntityCategory.DIAGNOSTIC,
        suggested_display_precision=1,
    ),
    SensorEntityDescription(
        key="forecast_trust_d1",
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:weather-partly-cloudy",
        entity_category=EntityCategory.DIAGNOSTIC,
        suggested_display_precision=2,
    ),
    SensorEntityDescription(
        key="forecast_trust_d2",
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:weather-cloudy-clock",
        entity_category=EntityCategory.DIAGNOSTIC,
        suggested_display_precision=2,
    ),
    SensorEntityDescription(
        key="forecast_dampening_factor",
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:tune-vertical-variant",
        suggested_display_precision=3,
    ),
    SensorEntityDescription(
        key="forecast_source",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SensorEntityDescription(
        key="charging_recommendation",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),

    # ============================================================================
    # VPP GRID-EVENT DISPATCH (#580)
    # ============================================================================
    SensorEntityDescription(
        key="vpp_event",
        icon="mdi:transmission-tower",
    ),

    # ============================================================================
    # NIGHT WINDOW
    # ============================================================================
    SensorEntityDescription(
        key="night_start_time",
    ),
    SensorEntityDescription(
        key="night_end_time",
    ),
    SensorEntityDescription(
        key="night_window_hours",
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement="h",
    ),

    # ============================================================================
    # DYNAMIC TARIFF (Phase 1)
    # ============================================================================

    SensorEntityDescription(
        key="tariff_current_import_rate",
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="tariff_current_export_rate",
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="tariff_price_level",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SensorEntityDescription(
        key="tariff_provider",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SensorEntityDescription(
        key="tariff_next_cheap_start",
    ),

    # ============================================================================
    # HEAT PUMP (Phase 2)
    # ============================================================================

    SensorEntityDescription(
        key="heat_pump_mode",
    ),
    SensorEntityDescription(
        key="heat_pump_sg_ready_state",
        state_class=SensorStateClass.MEASUREMENT,
    ),
    # #432: diagnostic sensor exposing WHY the heat pump is or is not
    # registered. State is one of six strings (registered_sg_ready /
    # registered_climate_only / registered_sg_ready_and_climate /
    # not_configured / partial_sg_ready_only_relay1 /
    # partial_sg_ready_only_relay2). Attributes expose the resolved
    # entity ids + live HA state of each. The whole point is to let
    # users with non-standard wiring (ESP relays / Shellies / Nibe
    # Modbus template switches) self-diagnose remotely.
    SensorEntityDescription(
        key="heat_pump_registration_status",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    # (#769) The heat pump's ledger row — the same four horizons every other
    # consumer already had. On a heat-pump house this is the largest
    # controllable load in the building and until now it had no kWh anywhere:
    # it vanished into the ``home`` residual (#767). ``shifted_today`` is the
    # part SEM caused, split out by SG-Ready state, which is what turns
    # "SG-Ready shifted X kWh" from a claim into a measurement.
    SensorEntityDescription(
        key="heat_pump_energy_today",
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
    ),
    SensorEntityDescription(
        key="heat_pump_energy_month",
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
    ),
    SensorEntityDescription(
        key="heat_pump_energy_year",
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
    ),
    SensorEntityDescription(
        key="heat_pump_energy_total",
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
    ),
    SensorEntityDescription(
        key="heat_pump_energy_shifted_today",
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
    ),

    # ============================================================================
    # PV PERFORMANCE (Phase 5)
    # ============================================================================

    SensorEntityDescription(
        key="pv_daily_specific_yield",
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement="kWh/kWp",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SensorEntityDescription(
        key="pv_performance_vs_forecast",
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=PERCENTAGE,
        suggested_display_precision=1,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SensorEntityDescription(
        key="pv_estimated_annual_degradation",
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=PERCENTAGE,
        suggested_display_precision=1,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
    ),
    SensorEntityDescription(
        key="pv_degradation_trend",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
    ),
    # (#1022) One colour: does the plant do what the forecast said? The
    # numbers behind it (7-day ratio, dark minutes, days since a full day,
    # snow) are attributes. No verdict yet reads as unknown, not unavailable.
    SensorEntityDescription(
        key="pv_health",
        device_class=SensorDeviceClass.ENUM,
        options=["green", "yellow", "orange", "red"],
        icon="mdi:solar-panel",
    ),

    # ============================================================================
    # ENERGY ASSISTANT (Phase 6)
    # ============================================================================

    SensorEntityDescription(
        key="energy_optimization_score",
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement="points",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SensorEntityDescription(
        key="energy_tip",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SensorEntityDescription(
        key="energy_tip_category",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SensorEntityDescription(
        key="energy_ev_solar_percentage",
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=PERCENTAGE,
        suggested_display_precision=1,
    ),

    # ============================================================================
    # CONSUMPTION/SOLAR PREDICTOR (Phase 8, #3)
    # ============================================================================

    SensorEntityDescription(
        key="predictor_training_status",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SensorEntityDescription(
        key="predictor_model_accuracy",
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=PERCENTAGE,
        suggested_display_precision=0,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    # (#544) predicted_consumption_next_hour / predicted_consumption_today_kwh
    # / predicted_solar_next_hour removed — published, never charted/read.
    SensorEntityDescription(
        key="predicted_surplus_window",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),

    # ============================================================================
    # BATTERY CHARGE SCHEDULER (Phase 9, #6)
    # ============================================================================

    SensorEntityDescription(
        key="battery_scheduler_state",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SensorEntityDescription(
        key="battery_scheduler_target_soc",
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=PERCENTAGE,
        suggested_display_precision=0,
    ),
    SensorEntityDescription(
        key="battery_scheduler_deficit_kwh",
        # (#646) no ENERGY device_class — a computed deficit fluctuates;
        # the energy+MEASUREMENT pairing was invalid.
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        suggested_display_precision=1,
    ),
    SensorEntityDescription(
        key="battery_scheduler_reason",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),

    # ============================================================================
    # EV SESSION TRACKING
    # ============================================================================

    SensorEntityDescription(
        key="session_energy",
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
    ),
    SensorEntityDescription(
        key="session_solar_share",
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=PERCENTAGE,
        suggested_display_precision=1,
    ),
    SensorEntityDescription(
        key="session_cost",
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement="CHF",
    ),
    SensorEntityDescription(
        key="session_duration",
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement="min",
    ),

    # ============================================================================
    # BATTERY SESSION TRACKING
    # ============================================================================

    SensorEntityDescription(
        key="battery_session_type",
    ),
    SensorEntityDescription(
        key="battery_session_energy",
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        suggested_display_precision=2,
    ),
    SensorEntityDescription(
        key="battery_session_solar_share",
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=PERCENTAGE,
        suggested_display_precision=1,
    ),
    SensorEntityDescription(
        key="battery_session_cost",
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.TOTAL,
    ),
    SensorEntityDescription(
        key="battery_session_savings",
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.TOTAL,
    ),
    SensorEntityDescription(
        key="battery_session_duration",
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement="min",
        suggested_display_precision=0,
    ),
    SensorEntityDescription(
        key="battery_session_avg_power",
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfPower.WATT,
        suggested_display_precision=0,
    ),

    # ============================================================================
    # LIFETIME EV STATISTICS
    # ============================================================================

    SensorEntityDescription(
        key="lifetime_ev_energy",
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
    ),
    SensorEntityDescription(
        key="lifetime_ev_solar",
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
    ),
    SensorEntityDescription(
        key="lifetime_ev_cost",
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement="CHF",
    ),
    SensorEntityDescription(
        key="lifetime_ev_sessions",
        state_class=SensorStateClass.TOTAL_INCREASING,
    ),
    SensorEntityDescription(
        key="lifetime_ev_solar_share",
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=PERCENTAGE,
        suggested_display_precision=1,
    ),
    # (#793) the other two thirds of the split — battery-sourced kWh were in
    # the solar-share denominator but visible nowhere, so "not solar" and
    # "charged for" looked like the same number when they were two.
    SensorEntityDescription(
        key="lifetime_ev_battery_share",
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=PERCENTAGE,
        suggested_display_precision=1,
    ),
    SensorEntityDescription(
        key="lifetime_ev_grid_share",
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=PERCENTAGE,
        suggested_display_precision=1,
    ),
    SensorEntityDescription(
        key="vehicle_soc",
        device_class=SensorDeviceClass.BATTERY,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=PERCENTAGE,
        suggested_display_precision=1,
    ),
    # Estimated driving range (#245): from a real range entity if configured,
    # else derived from vehicle SOC × capacity ÷ consumption (ev_kwh_per_100km).
    SensorEntityDescription(
        key="ev_remaining_range",
        device_class=SensorDeviceClass.DISTANCE,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfLength.KILOMETERS,
        suggested_display_precision=0,
        icon="mdi:map-marker-distance",
    ),

    # ============================================================================
    # EV INTELLIGENCE (#106)
    # ============================================================================

    SensorEntityDescription(
        key="ev_taper_trend",
    ),
    # (#544) Dead fleet EV-intelligence sensors removed — written but read
    # by no card / generator / decision: ev_taper_ratio,
    # ev_taper_minutes_to_full, ev_estimated_soc, ev_last_full_charge,
    # ev_energy_since_full, ev_predicted_daily_consumption,
    # ev_battery_health. (ev_taper_trend kept — it's a DIAGNOSTIC_SENSOR.)
    # Multi-charger (#112)
    SensorEntityDescription(
        key="ev_charger_count",
        suggested_display_precision=0,
    ),
    SensorEntityDescription(
        key="diag_charger_count",
        entity_category=EntityCategory.DIAGNOSTIC,
        suggested_display_precision=0,
    ),

    # Diagnostics (System tab)
    SensorEntityDescription(
        key="diag_version",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SensorEntityDescription(
        key="diag_grid_mode",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SensorEntityDescription(
        key="diag_grid_sign",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SensorEntityDescription(
        key="diag_battery_sign",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    # #590 — diag_grid_sign_contradiction / diag_battery_sign_contradiction
    # retired into the one perception health surface (binary_sensor.sem_layer_
    # _mismatch, tagged perception:<signal>) + the diagnose cross_checks dump.
    SensorEntityDescription(
        key="diag_charger_control",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SensorEntityDescription(
        key="diag_battery_capacity",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SensorEntityDescription(
        key="diag_update_interval",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SensorEntityDescription(
        key="diag_observer_mode",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    # Diagnostics for the independent grid and inverter/Load lanes plus the
    # active gate state. Disabled by default — only meaningful once configured.
    SensorEntityDescription(
        key="diag_phase_guard_mode",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
    ),
    SensorEntityDescription(
        key="diag_phase_guard_safe",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
    ),
    SensorEntityDescription(
        key="diag_phase_guard_data_fresh",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
    ),
    SensorEntityDescription(
        key="diag_phase_guard_stop_reason",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
    ),
    _phase_guard_current_description(key="diag_grid_l1_current_a"),
    _phase_guard_current_description(key="diag_grid_l1_margin_a"),
    _phase_guard_current_description(key="diag_grid_l2_current_a"),
    _phase_guard_current_description(key="diag_grid_l2_margin_a"),
    _phase_guard_current_description(key="diag_grid_l3_current_a"),
    _phase_guard_current_description(key="diag_grid_l3_margin_a"),
    _phase_guard_current_description(key="diag_inverter_l1_current_a"),
    _phase_guard_current_description(key="diag_inverter_l1_margin_a"),
    _phase_guard_current_description(key="diag_inverter_l2_current_a"),
    _phase_guard_current_description(key="diag_inverter_l2_margin_a"),
    _phase_guard_current_description(key="diag_inverter_l3_current_a"),
    _phase_guard_current_description(key="diag_inverter_l3_margin_a"),
    # diag_ev_assist_headroom removed — observe-only instrumentation for #545
    # (the Zone-4 chicken-and-egg), now fixed + closed.
    SensorEntityDescription(
        key="diag_sensors_unavailable",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    # (#818) True while a steering input is dark — the cycles on which SEM
    # holds its committed command instead of steering on a fabricated 0.
    SensorEntityDescription(
        key="diag_inputs_degraded",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SensorEntityDescription(
        key="diag_ed_config",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
]



def _ensure_labels_registered(hass: HomeAssistant) -> None:
    """Create SEM's labels in HA's label registry (#670).

    ``async_update_entity(labels=...)`` stores label **IDs** verbatim: it does
    not validate them and it does not create them. SEM never touched the label
    registry, so for years it wrote ids HA had never heard of — the forward
    lookup worked (``labels(entity)`` returned them) while every reverse lookup
    returned nothing. ``label_entities('sem_monthly')`` -> 0, which is the
    entire point of the feature and everything the HA UI's label filter uses.

    That silence is also why the #667 drift went unnoticed for so long: with
    the registry side missing, a correct label and a typo'd one behaved
    identically.

    ``label_id`` is ``slugify(name)``, so creating a label *named* ``sem_daily``
    yields exactly the id ``SENSOR_LABEL_MAPPING`` already uses — no mapping
    layer. Create-only: an id that already exists is left completely alone, so
    a user who renamed or recoloured a SEM label keeps their change, and their
    own labels are never touched.

    Labels are cosmetic: nothing here may break sensor setup. The whole pass
    is wrapped, not just the write — reading an *unloaded* registry raises too
    (``AttributeError: no attribute '_label_data'``), which took the entire
    sensor platform down with it before this guard.
    """
    try:
        label_registry = lr.async_get(hass)
    except Exception as err:  # pragma: no cover - defensive
        _LOGGER.debug("Label registry unavailable — skipping registration: %s", err)
        return

    for label_id, description in SEM_LABELS.items():
        try:
            if label_registry.async_get_label(label_id) is not None:
                continue
            label_registry.async_create(name=label_id, description=description)
        except ValueError:
            # A label of that *name* exists under a different id — only
            # reachable if a user renamed one of their own labels to ours.
            # Theirs wins; we do not rename or delete user labels.
            _LOGGER.debug("Label name %s already in use — not creating", label_id)
        except Exception as err:
            _LOGGER.debug("Could not register label %s: %s", label_id, err)
            return


async def _apply_labels_to_sensors(hass: HomeAssistant, sensors) -> None:
    """Apply labels to SEM sensors for dynamic dashboard support."""
    # Must come first: applying an id that does not exist in the label
    # registry is accepted without complaint and resolves to nothing (#670).
    _ensure_labels_registered(hass)

    entity_registry = er.async_get(hass)

    for sensor in sensors:
        # Get labels for this sensor key
        sensor_key = sensor.entity_description.key
        labels = SENSOR_LABEL_MAPPING.get(sensor_key, set()).copy()

        if labels:
            try:
                # Update entity with labels
                entity_registry.async_update_entity(
                    sensor.entity_id,
                    labels=labels
                )
                _LOGGER.debug(
                    "Applied labels %s to sensor %s",
                    labels,
                    sensor.entity_id
                )
            except Exception as e:
                _LOGGER.warning(
                    "Failed to apply labels to sensor %s: %s",
                    sensor.entity_id,
                    e
                )


def _fix_entity_ids(
    hass: HomeAssistant,
    entry: ConfigEntry,
    descriptions: list,
    platform: str,
) -> None:
    """Fix entity_ids from pre-translation installs.

    When translations were missing, HA generated wrong entity_ids
    (e.g. sensor.sem instead of sensor.sem_forecast_peak_time_today).
    This finds entities by unique_id and renames them to the correct
    entity_id based on the description key.
    """
    try:
        registry = er.async_get(hass)
        # Build unique_id → expected entity_id map
        expected = {}
        for desc in descriptions:
            uid = f"sem_{desc.key}"
            expected_eid = f"{platform}.sem_{desc.key}"
            expected[uid] = expected_eid

        for entity_entry in er.async_entries_for_config_entry(registry, entry.entry_id):
            if entity_entry.domain != platform:
                continue
            uid = entity_entry.unique_id or ""
            if uid in expected:
                correct_eid = expected[uid]
                if entity_entry.entity_id != correct_eid:
                    # Check if the correct entity_id is available
                    existing = registry.async_get(correct_eid)
                    if existing is None:
                        registry.async_update_entity(
                            entity_entry.entity_id,
                            new_entity_id=correct_eid,
                        )
                        _LOGGER.info(
                            "Fixed entity_id: %s → %s (translation was missing at creation)",
                            entity_entry.entity_id, correct_eid,
                        )
    except Exception as e:
        _LOGGER.debug("Entity ID fix skipped: %s", e)


def _device_tariff_descriptions(hass, coordinator) -> list:
    """(#812) One daily cost sensor per device that has its own tariff."""
    from .coordinator.device_tariff import tariff_of
    controller = getattr(coordinator, "_surplus_controller", None)
    devices = getattr(controller, "_devices", None) or {}
    out = []
    for did, device in sorted(devices.items()):
        if not tariff_of(device).configured:
            continue
        name = str(getattr(device, "name", "") or did)
        out.append(SensorEntityDescription(
            key=f"daily_tariff_cost_{did}",
            name=f"{name} Tariff Cost Today",
            translation_key="per_device_tariff_cost",
            translation_placeholders={"device": name},
            device_class=SensorDeviceClass.MONETARY,
            state_class=SensorStateClass.TOTAL,
            native_unit_of_measurement=hass.config.currency,
            suggested_display_precision=2,
        ))
    return out


async def async_setup_entry(
    hass: HomeAssistant, entry: SEMConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Set up SEM Solar Energy Management sensors."""
    _LOGGER.info("Setting up SEM sensors for entry %s", entry.entry_id)

    coordinator: SEMCoordinator = entry.runtime_data
    # (#923) Only the sensors of modules this install has — UNKNOWN keeps.
    # The same list feeds the stale sweep below, which is what removes an
    # ABSENT module's leftovers from the registry.
    presence = presence_of(coordinator)
    static_descriptions = kept_descriptions("sensor", SENSOR_TYPES, presence)
    # (#891) The two house-meter sensors depend on a SETTING, not on
    # hardware, so the module table cannot answer for them. No sensor
    # named, no entities — and because the same list feeds the stale sweep
    # below, un-naming one removes them again.
    if not (coordinator.config or {}).get("house_power_sensor"):
        static_descriptions = [d for d in static_descriptions
                               if d.key not in ("house_meter_power",
                                                "house_meter_gap")]
    _LOGGER.info("Got coordinator, creating %d sensors", len(static_descriptions))

    sensors = [
        SEMSolarSensor(coordinator, description, entry.entry_id)
        for description in static_descriptions
    ]

    # Per-charger sensors (#131): create power + session sensors for each configured charger
    full_config = {**entry.data, **entry.options}
    ev_chargers = full_config.get("ev_chargers", [])
    _LOGGER.info("Per-charger setup: %d charger(s) in config", len(ev_chargers))
    per_charger_descriptions = []
    for _cidx, charger_cfg in enumerate(ev_chargers):
        cid = charger_cfg.get("id", "ev_charger")
        cname = charger_display_name(hass, charger_cfg, _cidx)  # (#1053)
        per_charger_descriptions.extend([
            SensorEntityDescription(
                key=f"charger_{cid}_power",
                name=f"{cname} Power",
                translation_key="per_charger_power",
                translation_placeholders={"charger": cname},
                device_class=SensorDeviceClass.POWER,
                state_class=SensorStateClass.MEASUREMENT,
                native_unit_of_measurement=UnitOfPower.WATT,
                suggested_display_precision=0,
            ),
            # Per-charger commanded current (#291): SEM's own authoritative
            # ``_current_setpoint`` — what SEM ASKED the charger to do, in amps.
            # Diagnostic counterweight to the upstream
            # ``sensor.keba_p30_max_current`` (and analogous KEBA/Wallbox/Easee
            # sensors) which can read stale after SEM sends ``set_current`` —
            # see #291 for the 2026-05-29 PROD observation. Trust this sensor
            # when you want "what is SEM trying to do"; trust the upstream
            # sensor for "what does the charger think it can do."
            SensorEntityDescription(
                key=f"charger_{cid}_commanded_current",
                name=f"{cname} Commanded Current",
                translation_key="per_charger_commanded_current",
                translation_placeholders={"charger": cname},
                device_class=SensorDeviceClass.CURRENT,
                state_class=SensorStateClass.MEASUREMENT,
                native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
                suggested_display_precision=1,
                entity_category=EntityCategory.DIAGNOSTIC,
            ),
            SensorEntityDescription(
                key=f"charger_{cid}_session_energy",
                name=f"{cname} Session Energy",
                translation_key="per_charger_session_energy",
                translation_placeholders={"charger": cname},
                device_class=SensorDeviceClass.ENERGY,
                state_class=SensorStateClass.TOTAL,
                native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
                suggested_display_precision=2,
            ),
            # #135: pass-through of the charger's own ``ev_session_energy_sensor``
            # value (e.g. KEBA's ``sensor.keba_p30_session_energy`` reading
            # 14.61 kWh across a multi-day session). SEM's ``session_energy``
            # above is an INTERNAL integration that resets on coordinator
            # reload and may differ from the charger's own counter — load-
            # bearing for solar-share / cost calculations, NOT a pass-through.
            # This new ``_external`` sensor surfaces the charger's truth
            # alongside it so users (and the dashboard) can compare. 0 with
            # no counter set up; unknown while the counter cannot be read.
            # (#1436) TOTAL_INCREASING: the charger resets its counter when
            # it likes and SEM cannot see when, so Home Assistant takes a
            # fall as a new session. As TOTAL it booked each fall as
            # negative use.
            SensorEntityDescription(
                key=f"charger_{cid}_session_energy_external",
                name=f"{cname} Session Energy (charger)",
                translation_key="per_charger_session_energy_external",
                translation_placeholders={"charger": cname},
                device_class=SensorDeviceClass.ENERGY,
                state_class=SensorStateClass.TOTAL_INCREASING,
                native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
                suggested_display_precision=2,
            ),
            SensorEntityDescription(
                key=f"charger_{cid}_session_solar_share",
                name=f"{cname} Solar Share",
                translation_key="per_charger_session_solar_share",
                translation_placeholders={"charger": cname},
                native_unit_of_measurement=PERCENTAGE,
                suggested_display_precision=0,
            ),
            SensorEntityDescription(
                key=f"charger_{cid}_taper_trend",
                name=f"{cname} Taper Trend",
                translation_key="per_charger_taper_trend",
                translation_placeholders={"charger": cname},
            ),
            SensorEntityDescription(
                key=f"charger_{cid}_taper_ratio",
                name=f"{cname} Taper Ratio",
                translation_key="per_charger_taper_ratio",
                translation_placeholders={"charger": cname},
                native_unit_of_measurement=PERCENTAGE,
                suggested_display_precision=0,
            ),
            # Per-charger daily energy (#193)
            SensorEntityDescription(
                key=f"charger_{cid}_daily_energy",
                name=f"{cname} Daily Energy",
                translation_key="per_charger_daily_energy",
                translation_placeholders={"charger": cname},
                device_class=SensorDeviceClass.ENERGY,
                state_class=SensorStateClass.TOTAL_INCREASING,
                native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
                suggested_display_precision=2,
            ),
            # Per-charger intelligence sensors (#193)
            SensorEntityDescription(
                key=f"charger_{cid}_estimated_soc",
                name=f"{cname} Estimated SOC",
                translation_key="per_charger_estimated_soc",
                translation_placeholders={"charger": cname},
                device_class=SensorDeviceClass.BATTERY,
                state_class=SensorStateClass.MEASUREMENT,
                native_unit_of_measurement=PERCENTAGE,
                suggested_display_precision=0,
            ),
            # #383: real per-charger vehicle SOC. Populated from the
            # charger's ``vehicle_soc_entity`` config; ``None`` /
            # unavailable when not configured. Multi-charger cards
            # used to mirror each other's SOC because the global
            # ``sem_vehicle_soc`` got context-swap clobbered across
            # the per-charger update loop; this sensor exposes the
            # correct per-charger value so the card stops needing
            # the global fallback.
            SensorEntityDescription(
                key=f"charger_{cid}_vehicle_soc",
                name=f"{cname} Vehicle SOC",
                translation_key="per_charger_vehicle_soc",
                translation_placeholders={"charger": cname},
                device_class=SensorDeviceClass.BATTERY,
                state_class=SensorStateClass.MEASUREMENT,
                native_unit_of_measurement=PERCENTAGE,
                suggested_display_precision=0,
            ),
            # (#440) per-charger _nights_until_charge and _charge_needed
            # were removed alongside the global versions — see comment
            # in the main SENSOR_TYPES block.
            SensorEntityDescription(
                key=f"charger_{cid}_taper_minutes_to_full",
                name=f"{cname} Minutes to Full",
                translation_key="per_charger_taper_minutes_to_full",
                translation_placeholders={"charger": cname},
                native_unit_of_measurement=UnitOfTime.MINUTES,
                suggested_display_precision=0,
            ),
        ])

    # v1.6.15: per-charger flow attribution sensors. Gated on
    # ``len(ev_chargers) > 1`` — for single-charger setups the fleet
    # ``sensor.sem_flow_*_to_ev_*`` entities are authoritative (each
    # fleet sensor IS the single charger's flow) and adding duplicates
    # would just clutter the entity registry. The dashboard generator's
    # Sankey card per-charger split (also v1.6.15) reads these entities.
    if len(ev_chargers) > 1:
        for _cidx, charger_cfg in enumerate(ev_chargers):
            cid = charger_cfg.get("id", "ev_charger")
            cname = charger_display_name(hass, charger_cfg, _cidx)  # (#1053)
            per_charger_descriptions.extend([
                SensorEntityDescription(
                    key=f"charger_{cid}_flow_solar_to_ev_power",
                    name=f"{cname} Solar → EV Power",
                    translation_key="per_charger_flow_solar_to_ev_power",
                    translation_placeholders={"charger": cname},
                    device_class=SensorDeviceClass.POWER,
                    state_class=SensorStateClass.MEASUREMENT,
                    native_unit_of_measurement=UnitOfPower.WATT,
                    suggested_display_precision=0,
                ),
                SensorEntityDescription(
                    key=f"charger_{cid}_flow_grid_to_ev_power",
                    name=f"{cname} Grid → EV Power",
                    translation_key="per_charger_flow_grid_to_ev_power",
                    translation_placeholders={"charger": cname},
                    device_class=SensorDeviceClass.POWER,
                    state_class=SensorStateClass.MEASUREMENT,
                    native_unit_of_measurement=UnitOfPower.WATT,
                    suggested_display_precision=0,
                ),
                SensorEntityDescription(
                    key=f"charger_{cid}_flow_battery_to_ev_power",
                    name=f"{cname} Battery → EV Power",
                    translation_key="per_charger_flow_battery_to_ev_power",
                    translation_placeholders={"charger": cname},
                    device_class=SensorDeviceClass.POWER,
                    state_class=SensorStateClass.MEASUREMENT,
                    native_unit_of_measurement=UnitOfPower.WATT,
                    suggested_display_precision=0,
                ),
                # Energy counters — integrated by ``FlowCalculator.integrate_energy_flows``
                # daily-resetting, surfaced as TOTAL so HA Energy
                # dashboard can use them in the EV-source breakdown.
                SensorEntityDescription(
                    key=f"charger_{cid}_flow_solar_to_ev_energy",
                    name=f"{cname} Solar → EV Energy",
                    translation_key="per_charger_flow_solar_to_ev_energy",
                    translation_placeholders={"charger": cname},
                    device_class=SensorDeviceClass.ENERGY,
                    state_class=SensorStateClass.TOTAL,
                    native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
                    suggested_display_precision=2,
                ),
                SensorEntityDescription(
                    key=f"charger_{cid}_flow_grid_to_ev_energy",
                    name=f"{cname} Grid → EV Energy",
                    translation_key="per_charger_flow_grid_to_ev_energy",
                    translation_placeholders={"charger": cname},
                    device_class=SensorDeviceClass.ENERGY,
                    state_class=SensorStateClass.TOTAL,
                    native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
                    suggested_display_precision=2,
                ),
                SensorEntityDescription(
                    key=f"charger_{cid}_flow_battery_to_ev_energy",
                    name=f"{cname} Battery → EV Energy",
                    translation_key="per_charger_flow_battery_to_ev_energy",
                    translation_placeholders={"charger": cname},
                    device_class=SensorDeviceClass.ENERGY,
                    state_class=SensorStateClass.TOTAL,
                    native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
                    suggested_display_precision=2,
                ),
            ])

    # (#923) Battery → EV needs a battery: without one the per-charger split
    # of that flow is not built, and the stale sweep below (fed this same
    # list) removes what an earlier setup registered.
    if not keeps(presence, (Module.BATTERY,)):
        per_charger_descriptions = [
            d for d in per_charger_descriptions if "_flow_battery_to_ev_" not in d.key]

    for desc in per_charger_descriptions:
        sensors.append(SEMSolarSensor(coordinator, desc, entry.entry_id))

    # (#812) A device on its own tariff gets a daily cost sensor: its grid
    # kWh priced at that tariff. No tariff set, no sensor — and since this
    # list feeds the stale sweep below, clearing the tariff removes it.
    per_device_tariff_descriptions = _device_tariff_descriptions(
        hass, coordinator)
    for desc in per_device_tariff_descriptions:
        sensors.append(SEMSolarSensor(coordinator, desc, entry.entry_id))

    if per_charger_descriptions:
        _LOGGER.info("Created %d per-charger sensors for %d charger(s)",
                      len(per_charger_descriptions), len(ev_chargers))

    # v1.7.0 / #312: per-PV-string sensor surface. Auto-discovered at
    # config-flow time (``hardware_detection.discover_pv_strings_from_registry``)
    # and stashed on the coordinator's sensor reader via
    # ``set_pv_strings``. Gated on ≥ 2 strings to keep single-string
    # installs identical to today (no entity-registry clutter).
    #
    # Defensive getattr on the coordinator's reader handle — keeps test
    # mocks (``MagicMock``-only coordinators in ``test_integration.py``)
    # working when the reader isn't wired through.
    per_string_descriptions = []
    _sr = getattr(coordinator, "_sensor_reader", None)
    pv_strings = getattr(_sr, "_pv_strings", {}) if _sr is not None else {}
    pv_strings = pv_strings or {}
    if len(pv_strings) >= 2:
        # (#566) user-chosen names from options — a custom name replaces the
        # verbose default in the ENTITY name (so it shows in HA history / the
        # Energy Dashboard). The compact chip label lives in the string_name
        # attribute (see SEMSolarSensor.extra_state_attributes). Unnamed slots
        # keep "PV String N" so existing installs are unchanged.
        _pv_names = getattr(_sr, "_pv_string_names", {}) if _sr is not None else {}
        for slot in sorted(pv_strings.keys()):
            # ``slot`` is the normalised label ``pv1`` / ``pv2`` / ...
            n = slot.replace("pv", "")
            base = _pv_names.get(slot) or f"PV String {n}"
            per_string_descriptions.extend([
                SensorEntityDescription(
                    key=f"pv_string_{slot}_power",
                    name=f"{base} Power",
                    device_class=SensorDeviceClass.POWER,
                    state_class=SensorStateClass.MEASUREMENT,
                    native_unit_of_measurement=UnitOfPower.WATT,
                    suggested_display_precision=0,
                ),
                SensorEntityDescription(
                    key=f"pv_string_{slot}_daily_energy",
                    name=f"{base} Daily Energy",
                    device_class=SensorDeviceClass.ENERGY,
                    state_class=SensorStateClass.TOTAL,
                    native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
                    suggested_display_precision=2,
                ),
            ])
        for desc in per_string_descriptions:
            sensors.append(SEMSolarSensor(coordinator, desc, entry.entry_id))
        _LOGGER.info(
            "Created %d per-PV-string sensors for %d string(s) (#312)",
            len(per_string_descriptions), len(pv_strings),
        )

    # Phase A of per-battery card mirror — auto-discover the multi-
    # battery surface from the coordinator's sensor reader (single-
    # battery installs have one battery unit and produce zero
    # per-battery sensors, preserving today's fleet-sensor behaviour).
    # (#1171) A unit is a combined sensor or a two-sensor pair. Same
    # gating + getattr pattern as per-PV-string surface above.
    per_battery_descriptions = []
    _ed = getattr(_sr, "_energy_dashboard_config", None) if _sr is not None else None
    batt_list = battery_units(_ed)
    if len(batt_list) > 1:
        for idx in range(len(batt_list)):
            bid = f"b{idx + 1}"
            # Names are positional ("Battery b1 Power"), NOT derived from the
            # source entity. An earlier comment here described a
            # "Battery b1 — battery_1_lade_entladeleistung" form and computed
            # the label for it, but no description ever used the value; the
            # battery card supplies the readable name via ``friendly_name``.
            per_battery_descriptions.extend([
                SensorEntityDescription(
                    key=f"battery_{bid}_power",
                    name=f"Battery {bid} Power",
                    device_class=SensorDeviceClass.POWER,
                    state_class=SensorStateClass.MEASUREMENT,
                    native_unit_of_measurement=UnitOfPower.WATT,
                    suggested_display_precision=0,
                ),
                SensorEntityDescription(
                    key=f"battery_{bid}_soc",
                    name=f"Battery {bid} SOC",
                    device_class=SensorDeviceClass.BATTERY,
                    state_class=SensorStateClass.MEASUREMENT,
                    native_unit_of_measurement=PERCENTAGE,
                    suggested_display_precision=0,
                ),
                SensorEntityDescription(
                    key=f"battery_{bid}_status",
                    name=f"Battery {bid} Status",
                    # No device_class — values are localised strings
                    # ("charging" / "discharging" / "idle"); same shape
                    # as the existing fleet ``battery_status``.
                ),
                SensorEntityDescription(
                    key=f"battery_{bid}_capacity_kwh",
                    name=f"Battery {bid} Capacity",
                    device_class=SensorDeviceClass.ENERGY_STORAGE,
                    native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
                    suggested_display_precision=1,
                ),
            ])
        for desc in per_battery_descriptions:
            sensors.append(SEMSolarSensor(coordinator, desc, entry.entry_id))
        _LOGGER.info(
            "Created %d per-battery sensors for %d batter%s (Phase A)",
            len(per_battery_descriptions), len(batt_list),
            "y" if len(batt_list) == 1 else "ies",
        )

    _LOGGER.info("Adding %d sensors to Home Assistant", len(sensors))
    async_add_entities(sensors)

    # Fix entity_ids from pre-translation installs and clean up stale entities
    all_descriptions = (
        list(static_descriptions)
        + per_charger_descriptions
        + per_string_descriptions
        + per_battery_descriptions
        + per_device_tariff_descriptions
    )
    _fix_entity_ids(hass, entry, all_descriptions, "sensor")
    # (#1428) report what was built; ONE sweep after setup removes the rest
    report_built_keys(hass, entry, "sensor", (d.key for d in all_descriptions))

    # Apply labels to entities after they are created
    await _apply_labels_to_sensors(hass, sensors)


def _decision_attributes(coordinator, key: str) -> Dict[str, Any]:
    """(#1084) ``last_decision`` / ``strategy`` attributes for ``key``.

    ``charging_state`` carries the per-charger maps (there is no per-charger
    state entity; ``charger_<id>_charging_state`` is a key on it),
    ``battery_status`` / ``battery_<id>_status`` the battery's, and
    ``load_management_status`` the loads'.
    """
    from .coordinator.decision_log import (
        KIND_BATTERY, KIND_CHARGER, KIND_LOAD, DecisionLog, current,
        current_by_kind)
    try:
        log = getattr(coordinator, "decision_log", None)
        if not isinstance(log, DecisionLog):
            return {}
        if key == "charging_state":
            data = getattr(coordinator, "data", None) or {}
            strategies = {
                k[len("charger_"):-len("_strategy")]: v
                for k, v in data.items()
                if isinstance(k, str) and k.startswith("charger_")
                and k.endswith("_strategy")}
            return {"per_charger_last_decision": current_by_kind(KIND_CHARGER, coordinator),
                    "per_charger_strategy": strategies}
        if key == "battery_status":
            return {"per_battery_last_decision": current_by_kind(KIND_BATTERY, coordinator)}
        if key.startswith("battery_") and key.endswith("_status"):
            bid = key[len("battery_"):-len("_status")]
            # per-battery sensors only (b1, b2 …), not battery_priority_status
            if re.fullmatch(r"b\d+", bid):
                return {"last_decision": current(KIND_BATTERY, bid, coordinator)}
        if key == "load_management_status":
            return {"per_device_last_decision": log.last_by_kind(KIND_LOAD)}
    except Exception:  # noqa: BLE001 — attributes never break the entity
        _LOGGER.debug("decision attributes skipped", exc_info=True)
    return {}


# (#1170) A battery's own status is built from its own power reading, so it
# blinks and blanks on that reading's clock: held through the dark-read grace
# like the number beside it. (#1197) So are the fleet battery status and the
# grid status, each built from its fleet power. Every other text sensor shows
# its None at once.
_HELD_TEXT_KEY = re.compile(r"battery(_b\d+)?_status|grid_status")


async def _label_unitless_statistics(hass, entity_id: str, unit) -> bool:
    """(#1487) The price sensors had no unit; their stored history holds the
    same numbers. Name the new unit on that history once, so HA keeps its
    statistics instead of pausing them until someone clicks a repair (the
    Plan card reads past prices from them). Only a history WITHOUT a unit is
    labelled; a real unit, even a different one, is HA's repair to offer."""
    if not unit:
        return False
    try:
        from homeassistant.components.recorder import get_instance
        from homeassistant.components.recorder.statistics import get_metadata

        instance = get_instance(hass)
        meta = await instance.async_add_executor_job(
            lambda: get_metadata(hass, statistic_ids={entity_id}))
        row = (meta or {}).get(entity_id)
        if not row or row[1].get("unit_of_measurement"):
            return False
        # HA changes the unit only when the unit class comes with it; a
        # price has none
        instance.async_update_statistics_metadata(
            entity_id, new_unit_class=None, new_unit_of_measurement=unit)
    except Exception as e:  # noqa: BLE001 — no recorder, an odd row, a
        # refused write: the history stays as it is, HA offers its repair
        _LOGGER.debug("Price history of %s not labelled: %s", entity_id, e)
        return False
    _LOGGER.info("Price history of %s now in %s (#1487)", entity_id, unit)
    return True


class SEMSolarSensor(CoordinatorEntity, RestoreSensor):
    """SEM Solar Energy Management sensor with state persistence."""

    # Dark-read grace (03.09): a numeric measurement keeps its last good value
    # for SENSOR_DARK_READ_GRACE_S while its source is unreadable, and says so
    # via ``stale_s``. Overridable clock for tests.
    _now_monotonic = staticmethod(time.monotonic)
    _last_good_value = None
    _last_good_at = None
    _stale_s = 0
    # (#1436) the period start Home Assistant has, and when it last saw a
    # state (``_start_told``); set from the restored state when added
    _reset_told = None
    _reset_floor = None
    _reset_seen = None      # the last start seen in this run
    # (#1437) the value last published in its period, and that period
    _nb_floor = None
    _nb_period = None
    _attr_should_poll = False
    _attr_has_entity_name = True

    # #581 — recorder impact. Large UI-helper attributes (device maps, plan
    # rows, hourly curves, peak history) exist purely to feed the live
    # Lovelace cards; they have no historical/charting value but are
    # re-serialised on every 10 s coordinator cycle. Recorded, they dominate
    # the ``state_attributes`` table (the reporter measured 4.4 GB total, with
    # the ``devices`` map on ``controllable_devices_count`` alone at ~9 KiB per
    # write → 816 MiB in 10 days). ``_unrecorded_attributes`` keeps them on the
    # live state (cards still read them) while excluding them from the recorder.
    _unrecorded_attributes = frozenset({
        "devices",
        # (#1011) provenance of the SOC estimate — timestamps and labels
        # for the card and diagnostics, no charting value
        "anchor", "anchor_at", "start_declined_since", "start_declined_last",
        # (arc #921) live-card helpers, re-serialised every cycle
        "sink_verdicts",
        "export_guard",
        "anti_cycle_bounds",   # (#914) a constant off consts/bounds.py
        "device_list",
        "per_charger_states",
        "per_charger_plans",
        # (#1023/#1025) the EV card's departure and boost rows — config
        # echoes and a live "kWh left", no charting value
        "per_charger_departure",
        "battery_boost",
        "battery_boost_preview",
        "today_plan",
        "upcoming",
        "schedule_today",
        "rate_steps",   # (#1390) the price lane's rule prices, today+tomorrow
        "schedule_surplus_hours",
        "schedule_ev_hours",
        "energy_dashboard",
        "schedule",
        # (#657) ``top_5_peaks`` / ``top_5_peaks_formatted`` were dropped —
        # they were built from a coordinator key no producer ever wrote, so
        # neither attribute ever reached a state to be recorded.
        # #580 — VPP event history (UI/accounting helper, no charting value)
        "events",
        "last_event",
        # (#699) atomic balance snapshot for the cards — every value is
        # already recorded via its own sensor; recording the bundle again
        # would double the write volume for zero charting value.
        "power_snapshot",
        # (#896) the shed plan's watt figures on load_management_status —
        # they move every cycle of an episode; the verdict beside them
        # (``shed_path`` / ``shed_futile``) is recorded, these are not.
        "shed_need_w",
        "shed_sheddable_w",
        "uncontrolled_w",
        # (#829) charging_state carried these as RECORDED attributes, so a new
        # blob was stored every time any of them wiggled — battery_soc,
        # calculated_current and available_power are ALREADY their own recorded
        # entities (duplicated here for the card), and solar_sufficient /
        # battery_too_low / battery_needs_priority / the strategy strings are
        # live UI context with no charting value. They stay on the live state
        # (cards read them); the recorder stops re-storing them.
        "battery_soc",
        "calculated_current",
        "available_power",
        "solar_sufficient",
        "battery_too_low",
        "battery_needs_priority",
        "charging_strategy",
        "strategy_reason",
        # (#1084) the per-charger twin of the two above — live context
        "per_charger_strategy",
        # (#1084) one row per load, rewritten on each change; the event
        # and the logbook keep the history, the recorder need not
        "per_device_last_decision",
        "per_charger_phases",
        # (#944) the stand-down's countdown moves every cycle of an episode;
        # the Repair is the record, this is live card context.
        "per_charger_stop_war",
        "control_entities",
        "sources_available",
        # (#979) #814's detection report — the evidence the Config card's
        # Detected-hardware section draws — rode here RECORDED while its own
        # sibling ``control_entities`` above did not. Its size is (entities ×
        # scanned charger platforms): a ``near_misses`` entry per candidate
        # entity per platform, plus the prober's candidates and the census.
        # On RienduPre's box that crossed the recorder's 16 KB cap, so
        # ``diag_charger_control`` was never recorded AT ALL — not this
        # attribute, not the verdicts beside it — and every cycle logged
        # "State attributes … exceed maximum size of 16384 bytes". It is a
        # live-card helper rebuilt from the registry on demand: nothing about
        # it charts, and the diagnostics download carries the full report.
        "setup_checklist",  # (#1379) the card reads the live state
            "detection_report",
        # (#1221) the Energy Impact card's line under the daily CO2 avoided
        # (0.1 kWh, 1 g/kWh) — the state is the record, these are its parts
        "solar_used_kwh",
        "co2_kg_per_kwh_today",
    })

    # Sensors disabled by default (not used by dashboard template)
    DISABLED_BY_DEFAULT: set = set()

    # A price per kWh: the unit is the house currency + "/kWh" (#1081, #1487)
    PRICE_PER_KWH_SENSORS = frozenset({
        "heat_pump_cost_of_heat",
        "tariff_current_import_rate",
        "tariff_current_export_rate",
    })
    #: (#1487) which side of the tariff each price sensor shows
    RATE_SIDE = {"tariff_current_import_rate": "import",
                 "tariff_current_export_rate": "export"}

    # Diagnostic sensors (system status, not primary measurements)
    DIAGNOSTIC_SENSORS = {
        "charging_state", "grid_status", "solar_charging_status",
        "night_charging_status", "battery_priority_status",
        "charging_strategy", "battery_status",
        "load_management_status", "load_management_recommendation",
        "loads_currently_shed", "controllable_devices_count",
        "forecast_source", "charging_recommendation",
        "tariff_price_level", "tariff_provider", "tariff_next_cheap_start",
        "heat_pump_mode", "heat_pump_sg_ready_state", "heat_pump_registration_status",
        "pv_degradation_trend", "energy_tip", "energy_tip_category",
        "ev_taper_trend",
    }

    def __init__(
        self,
        coordinator: SEMCoordinator,
        description: SensorEntityDescription,
        entry_id: str,
    ) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator)
        self.entity_description = description

        self._attr_unique_id = f"sem_{description.key}"
        # (#1053) A per-charger sensor carries its own translation key with
        # the charger's name as a placeholder; its key (charger_<id>_power)
        # can never be declared in strings.json.
        self._attr_translation_key = description.translation_key or description.key
        self._attr_device_info = coordinator.device_info
        self._attr_suggested_object_id = f"sem_{description.key}"
        # Force stable entity ID regardless of HA language
        self.entity_id = f"sensor.sem_{description.key}"

        # Start unavailable — only become available after first coordinator update (#70)
        # Prevents zero-value spikes in history/energy dashboard during HA restart
        self._attr_available = False
        self._attr_native_value = None

        # #289 — ``sem_ev_power`` lagged the upstream KEBA charging-power
        # sensor by up to ~5 kW for several seconds because the coordinator
        # only re-reads on its 10 s cycle. For the EV-power sensor
        # specifically we ALSO subscribe to upstream state changes so the
        # published value matches reality within one HA dispatch instead
        # of one coordinator cycle. The energy balance
        # (``home_consumption_power``) stays on cycle granularity and
        # corrects itself the next tick — already self-healing.
        self._unsub_ev_power_track = None

        # Use HA configured currency for monetary sensors (instead of hardcoded CHF)
        if description.device_class == SensorDeviceClass.MONETARY:
            self._attr_native_unit_of_measurement = coordinator.hass.config.currency

        # (#1081) a rate, not a device_class HA recognises — the real
        # currency still comes from the house, the "/kWh" part does not.
        # (#1487) the import and export price too: HA's Energy dashboard
        # lists a price sensor only with a "<currency>/kWh" unit, so it can
        # use SEM's price and both count money with one price.
        if description.key in self.PRICE_PER_KWH_SENSORS:
            self._attr_native_unit_of_measurement = f"{coordinator.hass.config.currency}/kWh"

        # Entity category
        if description.key in self.DIAGNOSTIC_SENSORS:
            self._attr_entity_category = EntityCategory.DIAGNOSTIC

        # Disabled by default
        if description.key in self.DISABLED_BY_DEFAULT:
            self._attr_entity_registry_enabled_default = False

        # Set initial value from coordinator if available
        if coordinator.data:
            self._update_from_coordinator()

        # Set dynamic currency for cost sensors
        if description.key in ["daily_savings", "monthly_savings", "daily_costs", "monthly_costs",
                               "monthly_power_cost", "load_balancing_savings_potential",
                               "daily_battery_savings", "monthly_battery_savings",
                               "battery_discharge_value",
                               # (#770) what today's grid-charging cost
                               "daily_battery_grid_cost"]:
            self._attr_native_unit_of_measurement = coordinator.hass.config.currency

    async def async_added_to_hass(self) -> None:
        """Register callbacks and restore state when entity is added to hass."""
        # (#1436) before the first state is written: which period start
        # Home Assistant already has
        if self.entity_description.state_class == SensorStateClass.TOTAL:
            await self._restore_reset()
        if self.entity_description.key in self.PRICE_PER_KWH_SENSORS:
            # (#967) never a recorder read during setup: once HA has started
            from homeassistant.helpers.start import async_at_started

            unit = self.native_unit_of_measurement

            async def _label(hass) -> None:
                await _label_unitless_statistics(hass, self.entity_id, unit)

            self.async_on_remove(async_at_started(self.hass, _label))
        await super().async_added_to_hass()

        # Restore state for accumulating sensors (TOTAL state class)
        if self.entity_description.state_class == SensorStateClass.TOTAL:
            # Use RestoreSensor's async_get_last_sensor_data (returns native_value)
            if (last_sensor_data := await self.async_get_last_sensor_data()) is not None:
                try:
                    # Get the native value directly (not the formatted state string)
                    restored_value = last_sensor_data.native_value

                    if restored_value is not None:
                        # Check if restored state is from same energy day (07:00 offset)
                        from homeassistant.util import dt as dt_util
                        now = dt_util.now()
                        energy_day_start = now.replace(hour=7, minute=0, second=0, microsecond=0)
                        if now.hour < 7:
                            energy_day_start -= timedelta(days=1)

                        # Get last_changed from extra_data or use current time as fallback
                        # Note: SensorExtraStoredData doesn't store last_changed, so we restore unconditionally
                        # This is safe because daily reset in coordinator will handle stale data
                        self._attr_native_value = float(restored_value)
                        self._attr_native_unit_of_measurement = last_sensor_data.native_unit_of_measurement
                        self._restore_not_back(float(restored_value))
                        _LOGGER.info(
                            f"Restored {self.entity_description.key} to {restored_value} "
                            f"with unit {last_sensor_data.native_unit_of_measurement}"
                        )
                except (ValueError, TypeError) as e:
                    _LOGGER.warning(
                        f"Failed to restore state for {self.entity_description.key}: {e}"
                    )

        # #289 — wire the sub-cycle EV-power passthrough for the one
        # sensor that observably benefits (the dashboard reads it at
        # 1 s resolution; everything else is happy on the 10 s
        # coordinator cycle). Resolved here rather than in __init__
        # because the upstream entity IDs come from the coordinator's
        # config, which is fully populated by the time the entity is
        # added to hass.
        if self.entity_description.key == "ev_power":
            self._subscribe_ev_power_upstreams()

    @callback
    def _subscribe_ev_power_upstreams(self) -> None:
        """Subscribe to every upstream entity that feeds sem_ev_power.

        Resolution mirrors ``SensorReader._read_ev_power``:
          * multi-charger (``ev_chargers`` config has 2+ entries):
            sum of each charger's ``ev_charging_power_sensor``
          * single-charger / legacy: ``ev_power_sensor`` /
            ``ev_charging_power_sensor`` from the top-level config

        When any tracked upstream changes, re-sum from
        ``hass.states.get()`` (stateless, matches SensorReader exactly)
        and push the new value to ``sem_ev_power`` immediately.
        """
        config = self.coordinator.config or {}
        ev_chargers = config.get("ev_chargers") or []

        entity_ids: list[str] = []
        if len(ev_chargers) > 1:
            for ch in ev_chargers:
                cps = ch.get("ev_charging_power_sensor")
                if cps:
                    entity_ids.append(cps)
        else:
            # Single-charger / legacy: prefer the top-level sensor;
            # fall back to the per-charger entry if that's where the
            # config flow stored it.
            single = (
                config.get("ev_power_sensor")
                or config.get("ev_charging_power_sensor")
            )
            if not single and ev_chargers:
                single = ev_chargers[0].get("ev_charging_power_sensor")
            if single:
                entity_ids.append(single)

        if not entity_ids:
            # No upstream wired (config wizard skipped EV power, or
            # configured an Energy Dashboard derivation only). Cycle-
            # granularity is the best we can do; nothing to subscribe.
            return

        # Cache the resolved set so the callback re-sums from the same
        # entities (stateless re-read; matches SensorReader).
        self._ev_power_upstream_entities = list(entity_ids)
        self._unsub_ev_power_track = async_track_state_change_event(
            self.hass, entity_ids, self._handle_ev_power_change,
        )
        _LOGGER.debug(
            "#289 sem_ev_power tracking %d upstream(s): %s",
            len(entity_ids), entity_ids,
        )

    @callback
    def _handle_ev_power_change(self, event) -> None:
        """Re-sum upstream EV power on any tracked entity change."""
        total = 0.0
        any_valid = False
        for eid in self._ev_power_upstream_entities:
            # (#1202) Only a number counts: "nan" parsed and went into the
            # sum. In watts, as the coordinator's read of the same sensor.
            w = power_state_to_watts(self.hass.states.get(eid))
            if w is None:
                # Upstream momentarily unreadable — skip; the coordinator
                # cycle will re-read on its own cadence either way.
                continue
            total += w
            any_valid = True

        if not any_valid:
            # Don't flip to None mid-session over a transient
            # upstream-unavailable blip; coordinator will reconcile.
            return

        self._attr_native_value = round(total, 0)
        self._attr_available = True
        self.async_write_ha_state()

    async def async_will_remove_from_hass(self) -> None:
        """Remove callbacks when entity is removed from hass."""
        await super().async_will_remove_from_hass()
        # CoordinatorEntity already handles coordinator callbacks, no need to remove extra ones
        # #289 — clean up the EV-power upstream subscription.
        if self._unsub_ev_power_track is not None:
            self._unsub_ev_power_track()
            self._unsub_ev_power_track = None

    def _update_from_coordinator(self) -> None:
        """Update entity state from coordinator data."""
        if not self.coordinator.data:
            self._attr_available = False
            self._attr_native_value = None
            # (#979) WHY, not just whether — the log line in ``available``
            # reads this instead of calling every absence a fault.
            self._unavailable_reason = "the coordinator has published no cycle yet"
            return

        key = self.entity_description.key

        # Map sensor keys to coordinator data keys (only for keys that differ)
        # Most keys now match directly since the new coordinator provides them as-is
        key_mapping = {
            # These keys are now provided directly by the coordinator with the same name
            # No mapping needed - just use the key as-is
        }

        data_key = key_mapping.get(key, key)

        # Check if data key exists in coordinator data
        if data_key in self.coordinator.data:
            self._attr_available = True  # Data received — sensor is available (#70)
            value = self.coordinator.data[data_key]

            # Special handling for charging state
            if self.entity_description.key == "charging_state":
                value = self._format_charging_state(value)

            # (#638) The energy plan's STATE is a verdict key, never the
            # plan dict itself — a dict here would stringify into a >255-char
            # state and get rejected. The plan rides as attributes below.
            elif self.entity_description.key == "energy_plan":
                value = _energy_plan_state(value)

            # Special handling for battery status
            elif self.entity_description.key == "battery_status":
                battery_status_map = {
                    "idle": "Idle",
                    "charging": "Charging",
                    "discharging": "Discharging",
                    "full": "Full",
                    "standby": "Standby"
                }
                value = battery_status_map.get(value, value.capitalize() if isinstance(value, str) else value)

            # Special handling for grid status
            elif self.entity_description.key == "grid_status":
                grid_status_map = {
                    "import": "Importing",
                    "export": "Exporting",
                    "idle": "Idle",
                    "offline": "Offline"
                }
                value = grid_status_map.get(value, value.capitalize() if isinstance(value, str) else value)

            # (#1487) A price SEM could not read is not a price. The last
            # real one is held for the dark-read grace, then the sensor goes
            # dark, and HA's Energy dashboard waits for the next real price.
            elif self.entity_description.key in self.RATE_SIDE:
                _read = getattr(getattr(self.coordinator, "_tariff_provider", None),
                                "current_rate_is_read", None)
                if callable(_read) and _read(
                        self.RATE_SIDE[self.entity_description.key]) is False:
                    value = None

            # (#1191) No second formula for ``self_consumption_rate`` here:
            # the cycle always publishes it. A live-watt copy took the whole
            # export (a battery sale too) away from solar.

            # Convert ISO timestamp strings to datetime for TIMESTAMP sensors
            if (isinstance(value, str)
                    and self.entity_description.device_class == SensorDeviceClass.TIMESTAMP):
                try:
                    value = datetime.fromisoformat(value)
                except (ValueError, TypeError):
                    value = None

            # Convert string numbers to float/int for numeric sensors
            elif isinstance(value, str):
                if value.replace('.', '').replace('-', '').isdigit():
                    try:
                        value = float(value) if '.' in value else int(value)
                    except (ValueError, TypeError):
                        pass  # Keep as string if conversion fails
                else:
                    # For non-numeric strings on numeric sensors, treat as invalid
                    if (self.entity_description.device_class in [
                        SensorDeviceClass.POWER, SensorDeviceClass.ENERGY,
                        SensorDeviceClass.MONETARY, SensorDeviceClass.BATTERY
                    ]):
                        value = None

            # Set values and mark as available (but unavailable if value is None)
            # Exception: timestamp sensors (e.g. ev_last_full_charge) are available
            # even when None — "no event yet" is a valid state, not unavailable.
            # Dark-read grace (03.09: "it was very stable before"). A
            # numeric measurement (and a battery's own status, #1170:
            # ``_HELD_TEXT_KEY``) whose source is unreadable THIS cycle keeps
            # its last good value for SENSOR_DARK_READ_GRACE_S and reports
            # ``stale_s``; only a sustained outage blanks it. Never invents:
            # a value that was never read stays unavailable (#875), and the
            # coordinator's inputs_degraded / *_unavailable flags — the ones
            # that steer — are not touched by this. PROD 03.09 14:00–18:00:
            # 52–55 blinks per sensor, 13–15 % of the afternoon blank.
            _now = float(self._now_monotonic())
            if value is None and self._last_good_value is not None:
                _age = _now - float(self._last_good_at or _now)
                if _age <= SENSOR_DARK_READ_GRACE_S:
                    self._stale_s = int(_age)
                    self._attr_native_value = self._last_good_value
                    self._attr_available = True
                    return
                self._last_good_value = None
                self._last_good_at = None
            self._stale_s = 0
            # (#1399) Every text state, not one key: the strategy text grew
            # past 255 once the yield reason was put in front of it.
            value = _fit_state(value)
            value = self._not_back(value)
            if ((isinstance(value, (int, float)) and not isinstance(value, bool))
                    or (isinstance(value, str) and _HELD_TEXT_KEY.fullmatch(
                        self.entity_description.key))):
                self._last_good_value = value
                self._last_good_at = _now
            self._attr_native_value = value
            if (self.entity_description.device_class in (
                    SensorDeviceClass.TIMESTAMP, SensorDeviceClass.ENUM)
                    or _HELD_TEXT_KEY.fullmatch(self.entity_description.key)):
                # (#1022) an enum with no verdict yet is "unknown", a state
                # of its own — the sensor is there and says "not yet".
                # (#1197) So is a status SEM cannot tell while its power is
                # dark: the entity stays, and with it the decision
                # attributes the Why card reads (#1084).
                self._attr_available = True
            else:
                self._attr_available = value is not None
            self._unavailable_reason = (
                None if self._attr_available
                else "the source read empty past the dark-read grace"
            )
        else:
            # Data key not found - mark as unavailable
            self._attr_available = False
            self._attr_native_value = None
            # (#979) The idle-charger case: SEM computes no flow/taper/session
            # number for a charger with no session behind it, so the key is
            # absent by design. Not a fault — the expected answer.
            self._unavailable_reason = (
                "SEM publishes no value for this key right now "
                "(nothing to compute)"
            )

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator."""
        self._update_from_coordinator()
        self.async_write_ha_state()

    @property
    def extra_state_attributes(self) -> Dict[str, Any]:
        """Return additional state attributes (+ ``stale_s`` while a dark
        source is being held, see the dark-read grace in
        ``_update_from_coordinator``)."""
        # Unbound on purpose: a test double may call the property's fget on
        # a MagicMock ``self`` (test_708) — the real base must still run.
        attrs = SEMSolarSensor._extra_state_attributes_base(self)
        # (#1053) The EV card names a charger from its power sensor. It used
        # to cut " Power" off the friendly name, which breaks once the name
        # is translated ("EV-lader Vermogen"); the name itself rides along.
        _desc = getattr(self, "entity_description", None)
        _ph = getattr(_desc, "translation_placeholders", None) or {}
        if (_ph.get("charger") and getattr(_desc, "translation_key", "")
                == "per_charger_power"):
            attrs = dict(attrs or {})
            attrs["charger_name"] = _ph["charger"]
        if getattr(self, "_stale_s", 0):
            attrs = dict(attrs or {})
            attrs["stale_s"] = int(self._stale_s)
        # (#979) The one exit gate. The RECORDED half of an entity's
        # attributes is published on a channel with a hard 16 KB cap, and
        # going over it costs the entity its ENTIRE history — the recorder
        # stores nothing, not just the oversize one. Every SEM sensor's
        # attributes leave through here, so a key that a future author
        # forgets to declare unrecorded (which is exactly what #814's
        # detection report did, class 24) can no longer take the whole set
        # down with it.
        return fit_state_attributes(
            attrs, getattr(self, "_unrecorded_attributes", None))

    def _extra_state_attributes_base(self) -> Dict[str, Any]:
        """Return additional state attributes."""
        if not self.coordinator.data:
            return {}

        # Base attributes.
        #
        # #581 — ``last_update`` was stamped with ``dt_util.now()`` on every
        # coordinator cycle (coordinator.py) and copied onto ALL ~177 SEM
        # entities. Because HA fires ``state_changed`` whenever the state OR any
        # attribute changes, this volatile timestamp forced a recorder write for
        # every SEM entity every 10 s — even sensors whose real value never
        # changed (e.g. ``yearly_co2_avoided``). That drove ~70% of all
        # ``states`` rows in the reporter's DB (15.7 M rows / 1.9 GB). It was
        # never consumed by any dashboard card, and the diagnostics service
        # reads ``last_update``/``delta_triggered`` from ``coordinator.data``
        # directly (not from entity attributes), so dropping them here has no
        # user-visible effect. ``delta_triggered`` was additionally never even
        # populated in coordinator data (always ``None``). Sensors that carry
        # their own genuinely-changing attributes still record normally; static
        # sensors now stop churning the recorder.
        attrs: Dict[str, Any] = {}

        # (#1382) a daily row held above its meter says by how much, and a
        # row that ended yesterday held says that too
        _key = self.entity_description.key
        if _key.startswith("daily_"):
            try:
                _calc = getattr(self.coordinator, "_energy_calculator", None)
                _cat = _key[len("daily_"):]
                _cat = _cat[: -len("_energy")] if _cat.endswith("_energy") else _cat
                # the calculator's own day, not a clock read of this sensor's
                _day = getattr(_calc, "booking_day", None)
                _now = _calc.held_above_meter(_day) if _calc and _day else {}
                if isinstance(_now, dict) and _cat in _now:
                    attrs["held_above_meter_kwh"] = _now[_cat]
                _ended = getattr(_calc, "day_end_held", None)
                if isinstance(_ended, dict) and _cat in _ended:
                    attrs["yesterday_ended_above_meter_kwh"] = _ended[_cat]
            except Exception:  # noqa: BLE001 — an attribute never costs a cycle
                pass

        # Add specific attributes based on sensor type
        if self.entity_description.key == "diag_version":
            # (#1381) The bundle token the server put on the card's URL. A
            # card whose own token differs is a cached copy from before an
            # update and asks the user to reload (25.11: an old card drew a
            # single "Off" button after the mode names changed).
            try:
                attrs["card"] = (getattr(self.hass, "data", None) or {}).get(f"{DOMAIN}_card_version")
            except Exception:  # noqa: BLE001 — an attribute never costs a cycle
                attrs["card"] = None
        if self.entity_description.key == "charging_state":
            # #351 M4 — per-charger effective state map. Makes the
            # disagreement visible: fleet ``charging_state`` may be
            # NIGHT_CHARGING_ACTIVE even when a specific charger's
            # ``charge_mode`` is solar_only (effective state SOLAR_IDLE).
            # Built from the ``charger_<id>_charging_state`` result keys
            # that the coordinator's per-charger loop emits.
            _per_charger_states = {}
            for k, v in self.coordinator.data.items():
                if k.startswith("charger_") and k.endswith("_charging_state"):
                    cid = k[len("charger_"):-len("_charging_state")]
                    _per_charger_states[cid] = v
            # #464 — per-charger plan rows. Same shape as ``today_plan``
            # below; the EV card's per-charger plan strip reads its own
            # charger's plan here (falling back to the fleet plan), so two
            # chargers with different targets/deadlines no longer show an
            # identical strip.
            _per_charger_plans = {}
            for k, v in self.coordinator.data.items():
                if k.startswith("charger_") and k.endswith("_today_plan"):
                    cid = k[len("charger_"):-len("_today_plan")]
                    _per_charger_plans[cid] = v or []
            # (#940) Per-charger contactor anti-cycle hold — the floor that
            # keeps a switch-controlled charger from being toggled every
            # 20 s. Published so "nothing is happening" reads as a decision
            # with a countdown instead of as SEM being stuck.
            _per_charger_anticycle = {}
            for k, v in self.coordinator.data.items():
                if k.startswith("charger_") and k.endswith("_anticycle_hold"):
                    cid = k[len("charger_"):-len("_anticycle_hold")]
                    _per_charger_anticycle[cid] = {
                        "holding": v,
                        "remaining_s": self.coordinator.data.get(
                            f"charger_{cid}_anticycle_hold_s"),
                    }
            # (#944) Per-charger stop-war stand-down — SEM holding fire while
            # the box keeps drawing. The EV card reads it so the tile says so
            # instead of passing for an ordinary charge.
            _per_charger_stop_war = {}
            for k, v in self.coordinator.data.items():
                if k.startswith("charger_") and k.endswith("_stop_war_stand_down"):
                    cid = k[len("charger_"):-len("_stop_war_stand_down")]
                    _per_charger_stop_war[cid] = {
                        "standing_down": bool(v),
                        "remaining_s": self.coordinator.data.get(
                            f"charger_{cid}_stop_war_stand_down_s"),
                        "power_w": self.coordinator.data.get(
                            f"charger_{cid}_stop_war_stand_down_w"),
                    }
            # (#804 Phase A) Observed phase model per charger: the
            # measured-W/A phase estimate + the user-named switch
            # capability's validation verdict. Observe-only surface.
            _per_charger_phases = {}
            for k, v in self.coordinator.data.items():
                if k.startswith("charger_") and k.endswith("_active_phases"):
                    cid = k[len("charger_"):-len("_active_phases")]
                    _per_charger_phases[cid] = {
                        "active_phases": v,
                        # (#1407) the charger's own highest phase current, A;
                        # None when it has no per-phase sensors
                        "measured_current": self.coordinator.data.get(
                            f"charger_{cid}_measured_current"),
                        "switch_entity": self.coordinator.data.get(
                            f"charger_{cid}_phase_switch_entity"),
                        "switch_valid": self.coordinator.data.get(
                            f"charger_{cid}_phase_switch_valid"),
                        # (#804 B/C) sequencer state + held belief
                        "switch_state": self.coordinator.data.get(
                            f"charger_{cid}_phase_switch_state"),
                        "believed_phases": self.coordinator.data.get(
                            f"charger_{cid}_believed_phases"),
                        # (#967) …and whether the MEASUREMENTS contradict the
                        # configured count. Beside the estimate on purpose:
                        # a verdict that lives only in coordinator.data is
                        # invisible to the card, and this block is where a
                        # reader already comes to ask about phases.
                        "phase_verdict": self.coordinator.data.get(
                            f"charger_{cid}_phase_verdict"),
                    }
            # (#1023/#1025) The EV card's departure rows per charger: the
            # default time, each weekday's own, the next departure, the two
            # plan knobs, the stamped top-up and the boost permission.
            _per_charger_departure = {}
            for k, v in self.coordinator.data.items():
                if k.startswith("charger_") and k.endswith("_departure"):
                    cid = k[len("charger_"):-len("_departure")]
                    _per_charger_departure[cid] = v
            # (#1085 Part B) this charger's one-off override, if any —
            # "override active (skip) until 22:00". Read from the same
            # dict Diagnose reads, keyed down to the ids known above so a
            # battery's override never shows on the EV card.
            _plan_overrides = self.coordinator.data.get("plan_overrides", {})
            _per_charger_plan_override = {
                cid: _plan_overrides[cid] for cid in _per_charger_states
                if _plan_overrides.get(cid)
            }
            attrs.update({
                "battery_soc": self.coordinator.data.get("battery_soc"),
                "calculated_current": self.coordinator.data.get("calculated_current"),
                "available_power": self.coordinator.data.get("available_power"),
                "battery_too_low": self.coordinator.data.get("battery_too_low"),
                "battery_needs_priority": self.coordinator.data.get("battery_needs_priority"),
                "solar_sufficient": self.coordinator.data.get("solar_sufficient"),
                "charging_strategy": self.coordinator.data.get("charging_strategy"),
                "strategy_reason": self.coordinator.data.get("charging_strategy_reason"),
                "per_charger_states": _per_charger_states,
                "per_charger_anticycle": _per_charger_anticycle,
                "per_charger_stop_war": _per_charger_stop_war,
                # (#1085 Part B) one-off override, per charger — empty
                # when none is active.
                "per_charger_plan_override": _per_charger_plan_override,
                # (#846) fire → check → adjust: the measured watts-per-amp
                # table, the samples still earning confidence, and every
                # refusal with its reason — plus the cold-start replay
                # report. The coordinator published both from the start;
                # NOTHING exposed them, so the diagnostic the docs promised
                # did not exist on any entity (found live on PROD 27.08,
                # after the learner had silently learned 20 samples).
                "ev_watts_per_amp": self.coordinator.data.get("ev_watts_per_amp"),
                "ev_watts_per_amp_replay": self.coordinator.data.get(
                    "ev_watts_per_amp_replay"),
                # EV charge-target deadline (#246) + tariff-optimized status (#247)
                "ev_target_time": self.coordinator.data.get("ev_target_time"),
                "ev_tariff_optimized": self.coordinator.data.get("ev_tariff_optimized"),
                "ev_tariff_waiting": self.coordinator.data.get("ev_tariff_waiting"),
                "ev_deadline_reachable": self.coordinator.data.get("ev_deadline_reachable"),
                "ev_deadline_hours": self.coordinator.data.get("ev_deadline_hours"),
                "ev_next_cheap_window": self.coordinator.data.get("ev_next_cheap_window"),
                # Today's plan rows (#282) — list of {when, kind, label, detail, values}.
                # sem-today-plan-card consumes this directly.
                "today_plan": self.coordinator.data.get("today_plan") or [],
                # Per-charger plan rows (#464) — {cid: [rows…]}.
                "per_charger_plans": _per_charger_plans,
                # Observed phase model (#804 Phase A) — {cid: {active_phases,
                # switch_entity, switch_valid}}.
                "per_charger_phases": _per_charger_phases,
                # (arc #921) the cycle's sink verdicts — {sink: {state, reason,
                # until}} — and the export guard's own state. The plan strip and
                # the grid card read these; the scalar twin is
                # ``sensor.sem_export_guard_state``.
                "sink_verdicts": self.coordinator.data.get("sink_verdicts") or {},
                "export_guard": self.coordinator.data.get("export_guard") or {},
                "per_charger_departure": _per_charger_departure,
                # (#1025) the boost that runs or how the last one ended, and
                # what the card needs to say what one would give
                "battery_boost": self.coordinator.data.get("battery_boost"),
                "battery_boost_preview": self.coordinator.data.get(
                    "battery_boost_preview"),
            })
        elif self.entity_description.key.startswith("daily_tariff_cost_"):
            # (#812) What the cost rests on: the device's grid kWh today and
            # its price and level now.
            did = self.entity_description.key[len("daily_tariff_cost_"):]
            attrs["grid_kwh_today"] = self.coordinator.data.get(
                f"daily_tariff_grid_kwh_{did}")
            attrs["price_now"] = self.coordinator.data.get(f"tariff_price_{did}")
            attrs["price_level"] = self.coordinator.data.get(f"tariff_level_{did}")
            # "house" while the own price cannot be read: the kWh are then
            # priced at the house rate
            attrs["price_source"] = self.coordinator.data.get(
                f"tariff_price_source_{did}")
            # (#1417) a meter shared with other devices: what it counted
            # today that none of them drew — that tariff's, not the house's
            unassigned = self.coordinator.data.get(f"tariff_meter_unassigned_kwh_{did}")
            if unassigned is not None:
                attrs["shared_meter_unassigned_kwh_today"] = unassigned
        elif self.entity_description.key == "yearly_feed_in_fees":
            # (#1077) Where a tiered fee stands: this year's export, the fee
            # on the next kWh, and where the next tier starts.
            attrs["export_this_year_kwh"] = self.coordinator.data.get(
                "tariff_export_ytd_kwh")
            attrs["fee_per_kwh_now"] = self.coordinator.data.get(
                "tariff_feed_in_fee_rate")
            attrs["next_tier_at_kwh"] = self.coordinator.data.get(
                "tariff_next_fee_tier_kwh")
        elif self.entity_description.key in (
            "roi_payback_years", "roi_annual_savings",
        ):
            # (#796) These two depend on the system age. While the install
            # date is the "Jan 1 this year" fallback rather than detected
            # from statistics, they are estimates and say so here instead
            # of presenting a guessed date as a measurement.
            attrs["install_date_estimated"] = bool(
                self.coordinator.data.get("roi_install_date_estimated")
            )
        elif (self.entity_description.key.startswith("charger_")
              and self.entity_description.key.endswith("_estimated_soc")):
            # #708 — the stale-sensor overshoot guard rides as attributes
            # of the per-charger Estimated SOC sensor (no new entities):
            # the session energy-accounted SOC, whether it is what
            # currently holds the charge stopped, and the provenance of the
            # reading the card's info line quotes.
            #
            # The age was originally computed client-side off the
            # vehicle_soc mirror's own ``last_changed``. That measured the
            # wrong interval: an entity going unavailable writes a new
            # state, so a dead sensor dated itself "0 min ago" and the info
            # line lost the value it was explaining exactly when the
            # estimate took over the gauge. The server now publishes the
            # last usable reading and the instant it was taken; the card
            # still does the subtraction, so nothing here moves per minute.
            cid_708 = self.entity_description.key[
                len("charger_"):-len("_estimated_soc")
            ]
            attrs.update({
                # (#1011) the reference behind the number, and a refused
                # start as its own fact — so a wrong anchor is visible here
                # instead of only in the store.
                "anchor": self.coordinator.data.get(
                    f"charger_{cid_708}_estimated_soc_anchor"
                ),
                "anchor_at": self.coordinator.data.get(
                    f"charger_{cid_708}_estimated_soc_anchor_at"
                ),
                "start_declined_since": self.coordinator.data.get(
                    f"charger_{cid_708}_start_declined_since"
                ),
                "start_declined_last": self.coordinator.data.get(
                    f"charger_{cid_708}_start_declined_last"
                ),
                "energy_accounted_soc": self.coordinator.data.get(
                    f"charger_{cid_708}_energy_accounted_soc"
                ),
                "estimate_stop_active": self.coordinator.data.get(
                    f"charger_{cid_708}_estimate_stop_active"
                ),
                "vehicle_soc_last": self.coordinator.data.get(
                    f"charger_{cid_708}_vehicle_soc_last"
                ),
                "vehicle_soc_last_at": self.coordinator.data.get(
                    f"charger_{cid_708}_vehicle_soc_last_at"
                ),
            })
        elif self.entity_description.key == "energy_plan":
            # (#638) SHADOW — what the joint planner WOULD do this energy
            # day. sem-energy-plan-card renders these directly; the log
            # lines and the ``diagnose`` stash carry the same plan in prose.
            # (#758) ``tomorrow`` and ``review`` go THROUGH the projection,
            # not around it: they land on this same state, so they have to
            # be inside the recorder's byte budget, not appended after it.
            #   tomorrow — (#638 consolidation / #722) the NEXT energy day's
            #     books for the card's Tomorrow view; live, never stamped.
            #   review   — (#755 pillar 4) what the record has to say, as
            #     machine codes the card translates. Survives the daytime
            #     hours when there is no plan to project.
            attrs.update(_energy_plan_attrs(
                self.coordinator.data.get("energy_plan"),
                extra={
                    "tomorrow": self.coordinator.data.get(
                        "energy_plan_tomorrow"),
                    "review": self.coordinator.data.get("energy_plan_review"),
                },
            ))
        elif self.entity_description.key == "forecast_source":
            # (#819) Which forecast integrations are installed, so the
            # Configuration card can offer what is actually there. It
            # rides this sensor's attributes because the card reads
            # ENTITY state/attributes — a key that only reaches
            # coordinator.data is invisible to it, which is how this
            # nearly shipped inert.
            attrs["sources_available"] = self.coordinator.data.get(
                "forecast_sources_available") or []
            # (#819) What the user ASKED for, and whether they got it. When a
            # chosen integration cannot be located SEM falls back to the
            # ladder — correct behaviour, but it used to happen in silence:
            # the picker went on showing the choice while the source showed
            # something else, and the only trace was a log line. Two very
            # different failures ("SEM cannot find your integration" and
            # "your setting never saved") wore the same face.
            _fr = getattr(self.coordinator, "_forecast_reader", None)
            if _fr is not None:
                attrs["requested_source"] = getattr(_fr, "requested_source", None)
                attrs["source_honoured"] = getattr(_fr, "honoured", True)
                # (#841) #838 made the multi-string TOTAL right but published
                # only the total. The parts are what the owner recognises, and
                # a string that has stopped reporting is visible in a list and
                # invisible in a sum.
                try:
                    planes = _fr.plane_breakdown()
                    attrs["planes"] = len(planes)
                    attrs["planes_today"] = planes
                except Exception:  # noqa: BLE001
                    pass
                # (#822) What every OTHER installed source says, and how well
                # each has actually predicted this roof. Side-by-side numbers
                # alone would mislead — they may describe differently
                # configured arrays — so the scores are what to read.
                try:
                    attrs["sources_now"] = _fr.peek_sources()
                except Exception:  # noqa: BLE001
                    pass
            try:
                accuracy = self.coordinator.source_accuracy()
                if accuracy:
                    attrs["source_accuracy"] = accuracy
                # (#822) Advice, not an action: the user taps to switch.
                rec = self.coordinator.source_recommendation()
                if rec:
                    attrs["recommended_source"] = rec["source"]
                    attrs["recommended_by_pct"] = rec["by_pct"]
                    attrs["recommended_days"] = rec["days"]
                    attrs["recommended_tomorrow_by_pct"] = rec.get(
                        "tomorrow_by_pct")
            except Exception:  # noqa: BLE001
                pass
        elif self.entity_description.key == "diag_charger_control":
            # (#814 Pillar B) the detection evidence report rides the charger
            # control diag sensor — the Config tab's Detected-hardware section
            # and bug reports read it here.
            attrs["detection_report"] = self.coordinator.data.get("detection_report")
            # (#1379) first-run checklist (small; same facts as the AI tool)
            attrs["setup_checklist"] = self.coordinator.data.get("setup_checklist")
            # (#824) Per-charger control-entity verdicts ride here too:
            # a verdict that lives only in coordinator.data is invisible
            # to the card AND to anyone reading a diagnostics download,
            # which is the same inert-half trap #819 nearly shipped.
            attrs["control_entities"] = {
                k: v for k, v in (self.coordinator.data or {}).items()
                if k.startswith("charger_")
                and (k.endswith("_control_valid")
                     or k.endswith("_control_reason"))
            }
        elif self.entity_description.key == "vpp_event":
            # #580 — per-event accounting for payment reconciliation.
            d = self.coordinator.data
            attrs.update({
                "direction": d.get("vpp_event_direction"),
                "started": d.get("vpp_event_started"),
                "delivered_kwh_so_far": d.get("vpp_event_delivered_kwh"),
                "observer": d.get("vpp_event_observer"),
                "reason": d.get("vpp_event_reason"),
                "last_event": d.get("vpp_last_event"),
                "events": d.get("vpp_events") or [],
            })
        elif self.entity_description.key == "charging_strategy":
            attrs.update({
                "reason": self.coordinator.data.get("charging_strategy_reason"),
                "reason_code": self.coordinator.data.get("charging_strategy_reason_code") or "",
                "reason_params": self.coordinator.data.get("charging_strategy_reason_params") or {},
                "charging_state": self.coordinator.data.get("charging_state"),
                "battery_soc": self.coordinator.data.get("battery_soc"),
                "forecast_remaining_today_kwh": self.coordinator.data.get("forecast_remaining_today_kwh"),
                "daily_ev_energy": self.coordinator.data.get("daily_ev_energy"),
                "forecast_available": self.coordinator.data.get("forecast_available"),
            })
        elif self.entity_description.key == "available_power":
            attrs.update({
                "solar_production": self.coordinator.data.get("solar_production_total"),
                # (#657) ``home_consumption_total`` was never published — the
                # coordinator's key is ``home_consumption_power``.
                "home_consumption": self.coordinator.data.get("home_consumption_power"),
                "safe_discharge_power": self.coordinator.data.get("safe_discharge_power"),
                "excess_solar": self.coordinator.data.get("excess_solar"),
            })
        elif self.entity_description.key == "home_consumption_power":
            # (#699) The ATOMIC balance snapshot for the cards, built by the
            # coordinator (which owns the #237/#444 home-hold state): a
            # known-incoherent cycle carries the LAST COHERENT set forward
            # (flagged ``held``) instead of a chimera of fresh and
            # substituted values — the cards' books add up at every render
            # by construction. Home is the carrier because it is the last
            # value computed FROM the others. Unrecorded — every value
            # already has its own recorded sensor.
            snap = self.coordinator.data.get("power_snapshot")
            if snap:
                attrs["power_snapshot"] = snap
        elif self.entity_description.key == "tariff_current_import_rate":
            # Rich price data for the price card (#257): level, summary, next
            # cheap window, and the upcoming hourly curve.
            d = self.coordinator.data
            attrs.update({
                "price_level": d.get("tariff_price_level"),
                "currency": d.get("tariff_currency"),
                "provider": d.get("tariff_provider"),
                "is_dynamic": d.get("tariff_is_dynamic"),
                "today_min": d.get("tariff_today_min_price"),
                "today_max": d.get("tariff_today_max_price"),
                "today_avg": d.get("tariff_today_avg_price"),
                "next_cheap_start": d.get("tariff_next_cheap_start"),
                "next_cheap_end": d.get("tariff_next_cheap_end"),
                "upcoming": d.get("tariff_upcoming"),
                "schedule_today": d.get("tariff_schedule_today"),
                # (#1390) a schedule or two-rate tariff's prices for today
                # and tomorrow; None on a dynamic tariff (``upcoming``)
                "rate_steps": d.get("tariff_rate_steps"),
            })
        elif self.entity_description.key == "heat_pump_registration_status":
            # #432: surface WHY the heat pump is or is not registered.
            # State is a single string from the six-value namespace
            # (see HeatPumpSensorData). Attributes expose the resolved
            # entity ids + their live HA state — so users can self-diagnose
            # remotely without us owning the hardware. Mirrors the #359
            # ``classifier_path`` pattern on tariff_price_level.
            d = self.coordinator.data
            attrs.update({
                "registered": d.get("heat_pump_registered"),
                "mode": d.get("heat_pump_mode"),
                "sg_ready_state": d.get("heat_pump_sg_ready_state"),
                "relay1_entity": d.get("heat_pump_relay1_entity"),
                "relay2_entity": d.get("heat_pump_relay2_entity"),
                "climate_entity": d.get("heat_pump_climate_entity"),
                "relay1_state": d.get("heat_pump_relay1_state"),
                "relay2_state": d.get("heat_pump_relay2_state"),
                "climate_state": d.get("heat_pump_climate_state"),
            })
        elif self.entity_description.key == "tariff_price_level":
            # #359: surface WHICH classifier path produced the current level.
            # Lets users in cold-start / unit-mismatch / derivative-entity
            # setups self-diagnose why they're stuck on ``normal`` without
            # having to ask a maintainer for a debug log.
            d = self.coordinator.data
            attrs.update({
                "classifier_path": d.get("tariff_classifier_path"),
                "provider": d.get("tariff_provider"),
                "is_dynamic": d.get("tariff_is_dynamic"),
                "current_import_rate": d.get("tariff_current_import_rate"),
            })
        elif self.entity_description.key == "battery_charge_pacing":
            # d binds PER BRANCH in this method — the block below the
            # spendable branch documents the UnboundLocalError that blanked
            # a whole listener when someone assumed otherwise.
            d = self.coordinator.data
            cp = d.get("charge_pacing") or {}
            attrs.update({
                "enabled": cp.get("enabled"),
                "cap_w": cp.get("cap_w"),
                "reason": cp.get("reason"),
                "reason_code": cp.get("reason_code"),
                # (#820 diag) why a day is "weak": the need vs what the day
                # model can fill, and the model itself per slot.
                "need_kwh": cp.get("need_kwh"),
                "fill_kwh_at_max": cp.get("fill_kwh_at_max"),
                # (#820) the drain the cap now covers, and the margin it carries
                "drain_kwh": cp.get("drain_kwh"),
                "headroom_pct": cp.get("headroom_pct"),
                "hw_max_charge_w": cp.get("hw_max_charge_w"),
                "slots": cp.get("slots"),
                "action": cp.get("action"),
                "full_at": cp.get("full_at"),
                "limit_entity": cp.get("entity"),
                # (#934) the SOC the decision ran on and, on a dark cycle,
                # how long it has been held — a blink reads as a small
                # number under an unchanged cap, not as a restore.
                "soc": cp.get("soc"),
                "soc_stale_s": cp.get("soc_stale_s"),
            })
        elif self.entity_description.key == "pv_health":
            # (#1022) the numbers behind the colour
            attrs.update(self.coordinator.data.get("pv_health_attrs") or {})
        elif self.entity_description.key == "battery_spendable_kwh":
            # (#778) Everything a user needs to argue with the number, on the
            # number itself. A budget nobody can check is one nobody trusts.
            #
            # `d` is bound per-branch in this method, not once at the top — the
            # first version of this block assumed otherwise and raised
            # UnboundLocalError on EVERY cycle, which HA reported as
            # "Unexpected error updating listener" and which blanked the whole
            # coordinator listener update rather than just this attribute.
            d = self.coordinator.data
            attrs.update({
                "why": d.get("battery_spendable_reason"),
                "dynamic_floor_pct": d.get("battery_dynamic_floor_pct"),
                "overnight_need_kwh": d.get("battery_overnight_need_kwh"),
                "expected_refill_kwh": d.get("battery_expected_refill_kwh"),
                "refill_why": d.get("battery_refill_reason"),
                # Surplus tomorrow physically cannot hold — spending this
                # tonight costs nothing at all.
                "clipped_kwh": d.get("battery_refill_clipped_kwh"),
                "measured_capacity_kwh": d.get("battery_measured_capacity_kwh"),
                "forecast_trust_d1": d.get("forecast_trust_d1"),
                # (#778 phase 6) The three states a card must tell apart, and
                # the progress behind the two that look like zero. Published as
                # a stable token beside the prose: the card switches on the
                # token and DISPLAYS the prose, so rewording a reason — or
                # translating it into any of sixteen languages — can never
                # change what gets rendered.
                "phase": d.get("planning_phase"),
                # (#827) On a Deye the spend runs at the INVERTER's own rate
                # — the card must say so rather than imply SEM chose it.
                "rate_caveat": d.get("battery_discharge_rate_caveat"),
                # (#915) Did the last battery control write TAKE? None until
                # a changed write has been judged; True/False after. The
                # failure side surfaces as a Repair; this is the success
                # side, which had no surface at all — PROD's first day on
                # the read-back could not show it working.
                "write_verified": d.get("battery_control_write_verified"),
                "write_strikes": d.get("battery_control_write_strikes"),
                # (2.1 audit) last night with hindsight — the reason to wait
                "last_night_surplus_kwh": d.get("battery_last_night_surplus_kwh"),
                "last_night_date": d.get("battery_last_night_date"),
                "nights_sealed": d.get("planning_nights_sealed"),
                "nights_required": d.get("planning_nights_required"),
                # (#845) the watched operating mode — observe, warn once,
                # never write
                "battery_operating_mode": d.get("battery_operating_mode"),
                # (#778) the spend trigger's own evidence: a token the card
                # switches on, the window's end, the block-implied rate
                "battery_sell_state": d.get("battery_sell_state"),
                "battery_sell_until": d.get("battery_sell_until"),
                "battery_sell_rate_w": d.get("battery_sell_rate_w"),
                "forecast_days_d1": d.get("forecast_days_d1"),
                "forecast_days_d2": d.get("forecast_days_d2"),
                "forecast_days_required": d.get("forecast_days_required"),
                # False = no source publishes that horizon at all. Distinct
                # from thin evidence: only one of the two resolves by waiting.
                "forecast_d1_available": d.get("forecast_d1_available"),
                "forecast_d2_available": d.get("forecast_d2_available"),
                # (#884) The three-state answer. `available` is a boolean to
                # a question with three answers, and the card rendered the
                # harshest: a fresh install with no records yet was told its
                # provider does not publish the horizon. `state` separates
                # learning from unsupported; `path` separates a sensor the
                # integration ships DISABLED (one toggle away) from one that
                # does not exist.
                "forecast_d1_state": d.get("forecast_d1_state"),
                "forecast_d2_state": d.get("forecast_d2_state"),
                "forecast_d2_path": d.get("forecast_d2_path"),
                "capacity_samples": d.get("battery_capacity_samples"),
                "capacity_drift_pct": d.get("battery_capacity_drift_pct"),
                "nameplate_capacity_kwh": self.coordinator.config.get(
                    "battery_capacity_kwh"),
            })
        elif self.entity_description.key == "forecast_dampening_factor":
            # #416: mirror the #359 ``classifier_path`` pattern — expose
            # WHICH branch of the dampening calculation produced the
            # current value so installs hitting an unexpected ceiling /
            # floor can self-diagnose without a maintainer reading the
            # debug log. PROD telemetry on 2026-06-04 showed 35% of
            # ``correction_factor`` records pinned at the post-shrinkage
            # ceiling without any visible signal — this attribute is the
            # signal.
            d = self.coordinator.data
            attrs.update({
                "dampening_path": d.get("forecast_dampening_path"),
                "confidence": d.get("forecast_dampening_confidence"),
                "live_ratio": d.get("forecast_dampening_live_ratio"),
                "normalized_ratio": d.get("forecast_dampening_normalized_ratio"),
                "smoothed_ratio": d.get("forecast_dampening_smoothed_ratio"),
                "pre_clamp": d.get("forecast_dampening_pre_clamp"),
                "correction_factor_historical": d.get("forecast_correction_factor"),
            })
        elif self.entity_description.key == "forecast_remaining_today_kwh":
            # (#1068) The state stays raw (#598: same basis as "Forecast
            # today"). The attributes say what the rest of the day looks
            # like once today's real yield is counted — the number the
            # plan's day reads while the intraday flag is on.
            d = self.coordinator.data
            factor = d.get("forecast_corrected_factor")
            raw = d.get("forecast_remaining_today_kwh")
            corrected = None
            if isinstance(factor, (int, float)) and isinstance(raw, (int, float)):
                corrected = round(max(0.0, raw) * factor, 2)
            attrs.update({
                "corrected_kwh": corrected,
                "correction_floor": d.get("forecast_corrected_floor"),
                "correction_path": d.get("forecast_dampening_path"),
                "intraday_forecast": bool(self.coordinator.config.get(
                    "intraday_forecast", False)),
            })
        elif self.entity_description.key == "daily_co2_avoided":
            # (#1088) which grid intensity the CO2 books use right now: the
            # source kind (never its entity id), the value, whether the fixed
            # Swiss average is in force, and whether the live value counts.
            st = getattr(self.coordinator, "_grid_co2_status", None) or {}
            d = self.coordinator.data
            attrs.update({
                "co2_source": st.get("source", "none"),
                "co2_kg_per_kwh": st.get("kg_per_kwh"),
                "co2_fallback_kg_per_kwh": GRID_CO2_KG_PER_KWH,
                "co2_live": bool(self.coordinator.config.get(
                    "co2_live_intensity", False)),
                # (#1221) the kWh this sensor counts and the kg per kWh it
                # used today — the Energy Impact card shows these, so it
                # never works the figure out again on its own
                "solar_used_kwh": d.get("daily_co2_solar_used_kwh"),
                "co2_kg_per_kwh_today": d.get("daily_co2_kg_per_kwh"),
            })
        elif self.entity_description.key == "heat_pump_cost_of_heat":
            # (#1081) the COP this price was divided by, and where it came
            # from — the card says "COP now 3.4 at 6 °C" from these two
            d = self.coordinator.data
            attrs.update({
                "cop_used": d.get("heat_pump_cop"),
                "cop_source": d.get("heat_pump_cop_source"),
                "outdoor_c": d.get("heat_pump_cop_outdoor_c"),
                # (#1081) a code, not a sentence: the card words it
                "cop_hint": ("set_cop_curve"
                             if d.get("heat_pump_cop_source") == "flat" else None),
            })
        elif self.entity_description.key in ("daily_costs", "monthly_costs", "yearly_costs"):
            # (#1321) what SEM paid per bought kWh against the hours'
            # average price — only on a dynamic tariff (else no keys)
            d = self.coordinator.data
            period = self.entity_description.key.split("_")[0]
            if d.get("price_comparison"):
                attrs.update({
                    "avg_price_paid": d.get(f"{period}_avg_price_paid"),
                    "avg_price_hours": d.get(f"{period}_avg_price_hours"),
                })
        elif self.entity_description.key == "forecast_correction_factor":
            d = self.coordinator.data
            attrs.update({
                "correction_path": d.get("forecast_correction_path"),
                "bucket_size": d.get("forecast_correction_bucket_size"),
                "weather_category": d.get("forecast_weather_category"),
                "history_days": d.get("forecast_history_days"),
            })
        elif self.entity_description.key == "load_management_status":
            # (#433, #896) why the shedder did what it did: the state
            # machine's paths and the plan's verdict. The verdict strings
            # change on transitions and earn a history row; the watt
            # figures move every cycle of an episode and stay live-only
            # (``_unrecorded_attributes``, #829).
            for key in (
                "state_decision_path", "process_path", "action_path",
                "last_error", "shed_path", "shed_futile",
                "shed_need_w", "shed_sheddable_w", "uncontrolled_w",
                # (#1048) the phase guard's verdict and its held loads
                "phase_shed_path", "phase_held",
                # (#1021) the grid operator's relay — the Control banner
                "shed_signal_state", "shed_signal_active",
                "shed_signal_cap_kw", "shed_signal_since",
                "shed_signal_locked",
            ):
                attrs[key] = self.coordinator.data.get(key)
            # Add device list details for dashboard table
            devices = self.coordinator.data.get("load_management_devices", {})
            if devices:
                # Attribute is ``devices``; the coordinator key it comes from
                # is ``load_management_devices`` (both are in
                # ``_unrecorded_attributes`` under the ATTRIBUTE name).
                attrs["devices"] = devices
                # Also add a formatted list for easy display
                device_list = []
                for device_id, device_info in devices.items():
                    device_list.append({
                        "id": device_id,
                        "name": device_info.get("friendly_name", device_id),
                        "priority": device_info.get("priority", 5),
                        "critical": device_info.get("is_critical", False),
                        # (#780) both axes; ``controllable`` stays for one
                        # release under its old (mixed) meaning.
                        "has_control_handle": _has_control_handle(device_info),
                        "control_mode": device_info.get("control_mode"),
                        "controllable": _may_actuate(device_info),
                        "power": device_info.get("power_rating", 0),
                        "available": device_info.get("is_available", False),
                    })
                attrs["device_list"] = device_list
        elif self.entity_description.key == "controllable_devices_count":
            # Expose full device list for the drag-and-drop priority card
            # Prefer UnifiedDeviceRegistry (single source of truth) over load_manager
            try:
                registry = getattr(self.coordinator, '_device_registry', None)
                if registry:
                    attrs["devices"] = registry.get_devices_for_sensor()
                    # (#914) the anti-cycle range, from the ONE bounds table,
                    # so the card never re-declares it. Constant per
                    # release: unrecorded.
                    from .consts.bounds import BOUNDS as _B
                    _r = _B["anti_cycle_window_min"]
                    attrs["anti_cycle_bounds"] = {
                        "min": _r.min, "max": _r.max, "step": _r.step}
                elif hasattr(self.coordinator, '_load_manager') and self.coordinator._load_manager:
                    lm_data = self.coordinator._load_manager.get_load_management_data()
                    devices = lm_data.get("devices", {})
                    if devices:
                        attrs["devices"] = {
                            device_id: {
                                "name": info.get("friendly_name", device_id),
                                "priority": info.get("priority", 5),
                                # (#780) capability and permission, separately
                                "has_control_handle": _has_control_handle(info),
                                "user_hands_off": _user_hands_off(info),
                                "control_mode": info.get("control_mode"),
                                "is_controllable": _may_actuate(info),
                                "is_critical": info.get("is_critical", False),
                                "power_rating": info.get("power_rating", 0),
                                "power_entity": info.get("power_entity"),
                                "switch_entity": info.get("switch_entity"),
                                "is_available": info.get("is_available", False),
                                "is_on": info.get("is_on", False),
                                "current_power": info.get("current_power", 0),
                                "device_type": info.get("device_type", "unknown"),
                            }
                            for device_id, info in devices.items()
                        }
            except Exception:
                pass
        elif self.entity_description.key == "target_peak_limit":
            # (#717 redesign) The Control-tab slider needs to know whether
            # the system is currently unlimited to render its MAX notch as
            # "Unlimited" instead of a stale 80.0 kW number.
            attrs["peak_limit_unlimited"] = self.coordinator.data.get(
                "peak_limit_unlimited", False
            )
            # (#909) The #864 slot guard's live numbers, on the entity that
            # carries the limit they defend. The card showed a 15-minute
            # AVERAGE labelled "Current Peak" and nothing about the budget
            # that actually bounds the next command, which is how 4.9 kW of
            # charging and a 4.36 kW "margin" could appear side by side and
            # read as a contradiction (03.09). None when the install is
            # uncapped or the guard has not published yet — never 0, which
            # would draw a slot nobody measured.
            attrs["peak_slot_allowed_w"] = self.coordinator.data.get(
                "peak_slot_allowed_w"
            )
            attrs["peak_slot_used_kwh"] = self.coordinator.data.get(
                "peak_slot_used_kwh"
            )
        elif self.entity_description.key == "monthly_consecutive_peak":
            # (#657) The ``top_5_peaks`` / ``top_5_peaks_formatted`` pair used
            # to be built here from ``peak_history_top5`` — a key no producer
            # was ever written for, in this repo's whole history. The
            # formatter ran on an empty list every cycle and the attributes
            # never appeared. Removed rather than invented: a real top-5 peak
            # history means querying recorder statistics, which is a feature,
            # not a bug fix. ``monthly_consecutive_peak`` (the state) and the
            # three attributes below are unaffected.
            attrs["target_peak_limit"] = self.coordinator.data.get("target_peak_limit", 5.0)
            attrs["peak_trend"] = self.coordinator.data.get("peak_trend", "Unknown")
            attrs["tariff_type"] = self.coordinator.data.get("tariff_type", "unknown")

        # Schedule card hourly data (#63) — attached to surplus_total_w
        if self.entity_description.key == "surplus_total_w":
            attrs["schedule_surplus_hours"] = self.coordinator.data.get("schedule_surplus_hours", [])
            attrs["schedule_ev_hours"] = self.coordinator.data.get("schedule_ev_hours", [])

        # Energy Dashboard mapping (#250) — attach full entity IDs so the System
        # card's Copy diagnostics can list the actual sensors, not just presence.
        if self.entity_description.key == "diag_ed_config":
            try:
                detail = self.coordinator.get_ed_config_detail()
                if detail:
                    attrs["energy_dashboard"] = detail
            except Exception:
                pass
            # (#923) What this install has — the verdict every platform and
            # the dashboard were built on. Support's first stop for "where is
            # my battery tab"; validate-sem.sh reads it too.
            presence = getattr(self.coordinator, "setup_presence", None)
            if isinstance(presence, dict):
                attrs["install_modules"] = presence_summary(presence)

        # Battery charge scheduler (#6) — attach schedule to state sensor
        if self.entity_description.key == "battery_scheduler_state":
            schedule = self.coordinator.data.get("battery_scheduler_schedule", {})
            if schedule:
                attrs["schedule"] = schedule

        # (#566) per-PV-string display name — the cards read this to label the
        # chip/diagram/legend (custom name from options, else compact "PVn").
        _key = self.entity_description.key
        if _key.startswith("pv_string_") and (
            _key.endswith("_power") or _key.endswith("_daily_energy")
        ):
            # key is pv_string_<slot>_power|_daily_energy; slot (pvN) is the
            # first token after the prefix.
            slot = _key[len("pv_string_"):].split("_", 1)[0]
            _sr = getattr(self.coordinator, "_sensor_reader", None)
            if _sr is not None:
                attrs["string_name"] = _sr.pv_string_display_name(slot)

        # (#1084) The newest command change per device, and the strategy per
        # charger — on the sensors that already exist, never a new entity.
        # One record each (not the buffer): the recorder's 16 KB cap.
        attrs.update(_decision_attributes(self.coordinator, _key))
        return attrs

    @property
    def available(self) -> bool:
        """Return if entity is available.

        (#979) An unavailable SEM sensor is a STATE, not a fault, and this
        line used to call every one of them a fault at WARNING. RienduPre's
        two wallboxes were simply idle — ``Paused``/``Waiting``, cable in, no
        session — so the flow/taper/session analytics had nothing to compute,
        their coordinator key was absent, and ~11 sensors per charger warned
        on every flap. That is absence spent as evidence (class 86): the
        surface had no notion of a state where "unavailable" is the correct
        answer, and the noise is what makes a real warning hard to find.

        What it DOES know is WHY — ``_update_from_coordinator`` took one of
        three branches to get here — so the line says the reason and drops to
        debug. The faults that are real have their own instruments: the
        coordinator logs its own failed update once for the whole integration
        (a per-entity copy is ~200 lines of one event), and a source that
        genuinely died raises ``inputs_degraded`` and a Repair.
        """
        self._update_from_coordinator()
        is_available = self._attr_available and self.coordinator.last_update_success
        # Log unavailability once per sensor, not every cycle
        if not is_available and not getattr(self, '_logged_unavailable', False):
            reason = (
                "the coordinator's last update failed"
                if not self.coordinator.last_update_success
                else getattr(self, "_unavailable_reason", None)
                or "no value published for this key"
            )
            _LOGGER.debug(
                "Sensor %s is unavailable: %s",
                self.entity_description.key, reason,
            )
            self._logged_unavailable = True
        elif is_available and getattr(self, '_logged_unavailable', False):
            _LOGGER.debug("Sensor %s is available again", self.entity_description.key)
            self._logged_unavailable = False
        return is_available

    @property
    def native_value(self) -> str | int | float | None:
        """Return the state of the sensor."""
        # Always update from coordinator to ensure fresh data in tests
        self._update_from_coordinator()
        return self._attr_native_value

    @property
    def last_reset(self) -> datetime | None:
        """Return the time when the sensor was last reset.

        For TOTAL sensors that reset periodically (daily/monthly), this property
        informs Home Assistant's statistics system about the reset cycle, preventing
        negative values in the Energy Dashboard.

        Returns:
            datetime | None: Reset timestamp for periodic sensors, None for lifetime totals
        """
        # Only apply to TOTAL sensors that reset periodically
        if self.entity_description.state_class != SensorStateClass.TOTAL:
            return None

        from homeassistant.util import dt as dt_util
        now = dt_util.now()
        sensor_key = self.entity_description.key
        # (#1437) a calendar period starts when the counter's own day does:
        # data read before midnight and published after it is still
        # yesterday's, and starting today's period with it booked it twice
        day_now = self._data_now(now)

        # (#1432) A device row rolls at sunrise; (#1436) a session row falls
        # to 0 when the next session starts; (#1438) the power charge falls
        # when load management books the month's first slot. The start is
        # published with the value, read from the same record, so the two
        # move together.
        start_key = period_start_key(sensor_key)
        if start_key is not None:
            raw = (self.coordinator.data or {}).get(start_key)
            return self._start_told(
                dt_util.parse_datetime(raw) if isinstance(raw, str) else None)

        # (#1176) The car's daily energy falls to 0 at the car day's start
        # (the Charge-by time), not at midnight. Saying midnight made the
        # recorder book the night's kWh again at 00:00 and a drop at the
        # car day's start.
        if sensor_key in CAR_DAY_SENSOR_KEYS:
            calc = getattr(self.coordinator, "_energy_calculator", None)
            start = calc.ev_last_reset() if calc is not None else None
            if start is not None:
                return self._start_told(start)

        # A day (from midnight), month or year counter; a lifetime total
        # (never reset) has None.
        return calendar_start(calendar_kind(sensor_key), day_now)

    def _start_told(self, start: Optional[datetime]) -> Optional[datetime]:
        """(#1436) The period start to publish as ``last_reset``.

        Home Assistant reads a new ``last_reset`` as a new period from 0, so
        a start may be published only in the cycle its period begins. A
        period already running is counted under the old ``last_reset``: None
        from a build without one, which is the upgrade, and also a beta
        rolled back and installed again inside the period (SEM's store still
        holds the start, Home Assistant forgot it). Its start now would
        count it again.

        ``_reset_told`` is the start Home Assistant has; ``_reset_floor`` is
        when it last saw a state; both come from the restored state
        (``_restore_reset``). A start is taken only when it is later than
        the told one (a new period starts after the last), and when:

        * it moved in this run: SEM saw the period begin;
        * or Home Assistant has an older start: the period it saw ended,
          while SEM was down;
        * or Home Assistant has none, and the start is after its last state:
          the period began while SEM was down.

        The period start is not when SEM entered it (a polar day row starts
        at 00:00 of the day before), so the floor is used only for the case
        that needs it. None is never taken: it starts no period, and a start
        that came back after a None would count its period again.
        """
        if start is not None and start.tzinfo is None:
            start = start.replace(tzinfo=_local_zone())
        told = self._reset_told
        if start is None or start == told:
            return told
        seen, self._reset_seen = self._reset_seen, start
        if told is not None and start < told:
            return told
        if seen is not None and start != seen:
            take = True
        elif told is not None:
            take = True
        else:
            floor = self._reset_floor
            take = floor is None or start > floor
        if take:
            self._reset_told = start
        return self._reset_told

    def _period_of(self, start: Optional[datetime]) -> Any:
        """(#1437) Which period a counter is in: the start for a counter
        with its own start, the day / month / year for the calendar ones,
        and None for a lifetime counter. Read without touching the
        ``last_reset`` bookkeeping (#1436)."""
        key = self.entity_description.key
        if start is None:
            return None
        if period_start_key(key) is not None or (
                key in CAR_DAY_SENSOR_KEYS and self._car_day_start() is not None):
            return round(start.timestamp())
        kind = calendar_kind(key)
        if kind == "day":
            return start.date()
        if kind == "month":
            return (start.year, start.month)
        if kind == "year":
            return start.year
        return None

    def _current_start(self) -> Optional[datetime]:
        """(#1437) The start of the counter's period now, from the same
        sources as ``last_reset``, with no side effects."""
        from homeassistant.util import dt as dt_util
        key = self.entity_description.key
        start_key = period_start_key(key)
        if start_key is not None:
            raw = (self.coordinator.data or {}).get(start_key)
            return dt_util.parse_datetime(raw) if isinstance(raw, str) else None
        if key in CAR_DAY_SENSOR_KEYS and self._car_day_start() is not None:
            return self._car_day_start()
        # as ``last_reset``: the car day keeps midnight until its first roll
        return calendar_start(calendar_kind(key), self._data_now(dt_util.now()))

    def _data_day(self) -> Optional[date]:
        """(#1437) The calendar day this cycle booked the counter under:
        the flow calculator's day for a flow or PV string row, the energy
        calculator's for the rest. None before the first cycle."""
        key = self.entity_description.key
        if "flow_" in key or key.startswith("pv_string_"):
            day = getattr(getattr(self.coordinator, "_flow_calculator", None),
                          "flow_day", None)
        else:
            day = getattr(getattr(self.coordinator, "_energy_calculator", None),
                          "booking_day", None)
        if isinstance(day, date) and not isinstance(day, datetime):
            return day
        return None

    def _data_now(self, now: datetime) -> datetime:
        """``now`` on the counter's own day (``_data_day``); the clock's
        day when the calculators have not booked one yet."""
        day = self._data_day()
        if day is None or day == now.date():
            return now
        return now.replace(year=day.year, month=day.month, day=day.day)

    def _car_day_start(self) -> Optional[datetime]:
        """(#1176) When the car day last began, or None before the first
        roll this run saw."""
        calc = getattr(self.coordinator, "_energy_calculator", None)
        start = calc.ev_last_reset() if calc is not None else None
        return start if isinstance(start, datetime) else None

    def _not_back(self, value: Any) -> Any:
        """(#1437) A counter never steps back inside its period — held
        by at most ``NEVER_BACK_MAX`` (``utils/never_back.py``). A
        TOTAL_INCREASING counter has no ``last_reset``: a fall Home
        Assistant reads as a reset starts a new cycle."""
        if (not is_never_back(self.entity_description.key)
                or not isinstance(value, (int, float))
                or isinstance(value, bool)
                or not math.isfinite(value)):
            return value
        period = self._period_of(self._current_start())
        floor = self._nb_floor if period == self._nb_period else None
        # A TOTAL_INCREASING counter: a fall Home Assistant reads as a reset
        # (below 90 %) and too large to be a wobble starts a new cycle. A
        # real reset of 0.1 or less (one charger's car day that took only
        # 0.1 kWh) is held until midnight ends the calendar period.
        if (floor is not None and self.entity_description.state_class
                == SensorStateClass.TOTAL_INCREASING
                and value < RESET_SHARE * floor
                and floor - value > NEVER_BACK_MAX):
            floor = None
        # A whole-number count moves in whole steps: one step is real.
        if isinstance(value, int) and (floor is None or float(floor).is_integer()):
            self._nb_floor, self._nb_period = value, period
            return value
        out = round(never_back(float(value), floor), 3)
        if out == value:
            out = value
        self._nb_floor, self._nb_period = out, period
        return out

    def _restore_not_back(self, restored: float) -> None:
        """(#1437) The restored value is the floor for the period it was
        published in (the restored ``last_reset``); without a known period
        a calendar counter starts with no floor."""
        if not is_never_back(self.entity_description.key):
            return
        told = self._reset_told
        period = self._period_of(told)
        if period is None and told is None and (
                self._current_start() is not None):
            return
        self._nb_floor, self._nb_period = restored, period

    async def _restore_reset(self) -> None:
        """(#1436) Read the ``last_reset`` Home Assistant has for this sensor,
        and when it last saw a state, from the restored state. With none
        saved, the floor is now: no period that began before this run is
        told, as no start Home Assistant could have counted is."""
        from homeassistant.util import dt as dt_util
        told = floor = None
        try:
            last = await self.async_get_last_state()
        except Exception:  # noqa: BLE001 — no restore: the floor is now
            last = None
        if last is not None:
            raw = last.attributes.get("last_reset")
            told = dt_util.parse_datetime(raw) if isinstance(raw, str) else None
            if told is not None and told.tzinfo is None:
                told = told.replace(tzinfo=_local_zone())
            floor = last.last_updated
        self._reset_told = told
        self._reset_floor = floor if floor is not None else dt_util.utcnow()
        self._reset_seen = None

    def _format_charging_state(self, state: str) -> str:
        """Format charging state to human-readable message (#62).

        The cosmetic ``1a9b3c9`` demotion guard (SOLAR_CHARGING_ACTIVE →
        SOLAR_CHARGING_ALLOWED when calc_current=0 and ev_power<500W)
        was removed in Phase D.2 (#282). Pre-D.2 it papered over the
        budget-formula disagreement between ``_build_charging_context``
        and ``_execute_ev_control``; the canonical-EVBudget unification
        eliminated that disagreement by construction, so the demotion
        is now dead code — verified across daytime battery_assist and
        nighttime MIN_PV soak in v1.6.0/1.6.1.
        """
        from .consts.states import get_status_message

        if not state or not self.coordinator.data:
            return "Unknown"

        return get_status_message(state, self.hass)