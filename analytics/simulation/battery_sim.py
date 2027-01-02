"""(#1083) Replay one recorded day through SEM's real battery decisions.

Each hour builds the ``BatteryView`` SEM would have seen, calls the real
``decide_battery(view)`` and lets the hour's energy follow the decision.
Solar, the house and the car stay as recorded (v1 limit); the battery
and the grid are what change. Both the recorded and the simulated hours
are priced with the same prices and SEM's own cost rule (``balance``).

This module imports no Home Assistant itself and needs no hass. The SEM
modules it drives are the real ones.

What an hour cannot tell SEM is filled with a default and named in
``DayResult.indicative_reasons`` (``DEFAULTS_TAKEN``). A day is
``indicative`` when an hour is missing, a price or SOC hour was not
recorded, or the day carries the ``gap`` tag.

The night plan: SEM's scheduler is evaluated once per day, standing for
its evening run before the day — with the day's own forecast (that run's
"tomorrow"), the day's house kWh and the day's first SOC. Prices as the
coordinator reads them (``scheduler_rates``): off-peak = the cheapest
hour in the 12 after the trigger hour (#1566), peak = mean of the
07:00–20:00 hours — this day's hours stand in for the evening before.
The night runs from 00:00 to SEM's night end: sunrise, but never later
than ``night_latest_end`` (07:00), as ``time_manager`` has it. The night
ledger covers those hours; ``pack_night`` places the scheduler's deficit
as SEM's ``battery`` demand, and the real ``plan_gate`` answers each night
hour. Three rules keep the plan to what real SEM does (bug class 158):

* the negative-price charge is SEM's reactive gate: live SEM re-evaluates
  every 30 minutes with the price of that moment, so it charges only in
  the night hours whose own price is below 0 — never a whole night at
  positive prices because one hour was negative;
* a day with no stored forecast (a backfilled day) plans with the day's
  own solar as its forecast — perfect foresight, said in the day's notes —
  where the scheduler's no-forecast tier would plan the whole house from
  the grid even on a sunny day;
* the deficit is never more than the day needs: the deepest the house
  draws the pack below its midnight level before the sun refills it, less
  what the pack already holds above its reserve. Without this a bigger
  pack bought a bigger night charge for the same day.

Days chain. One run is one pack: the simulated kWh carries from one day
to the next (``simulate_period``). The first day of a stretch starts from
the recorded SOC × the install's real capacity (at most the new
capacity); a bigger reserve is filled on top, so a bigger pack does not
spend its first sunny hours filling a reserve it never uses. A gap of up
to ``BRIDGE_MAX_DAYS`` missing days does not end the stretch: the pack
keeps its level, moved by what the real pack gained or lost over the
missing days. A longer gap starts a new stretch. A day's ``delta`` is
simulated − actual cost, with no credit. What the simulated pack gained
over a stretch against what the real pack gained is valued ONCE, at the
stretch's mean import rate × √round-trip (``stored_energy_value``), and
shown as its own line — never folded into a day.

Hourly means: prices flat inside each hour are reproduced exactly;
15-minute prices and 15-minute peaks inside an hour are not seen, and
``kwh_over_limit`` is per hour.
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import date as _date, datetime, timedelta
from typing import (Any, Callable, Dict, List, Mapping, Optional, Union,
                    TYPE_CHECKING, cast)

from ...consts.battery_modes import reserve_soc_of
from ...consts.core import (
    DEFAULT_LOAD_MANAGEMENT_ENABLED,
    DEFAULT_NIGHT_LATEST_END,
    DEFAULT_PEAK_HYSTERESIS,
)
from ...consts.ev_charge_modes import DEFAULT_EV_CHARGE_MODE
from ...coordinator.home_battery_size import saved_home_size
from ...coordinator.battery_charge_scheduler import (
    BatteryChargeScheduler,
    SchedulerConfig,
    SchedulerState,
)
from ...coordinator.charger_types import (
    BatteryDecision,
    BatteryIntent,
    BatteryRuntime,
    BatteryView,
    FleetContext,
)
from ...coordinator.decide_battery import decide_battery
from ...coordinator.energy_plan_actuation import plan_gate
from ...coordinator.energy_planner import (
    Demand,
    LedgerSlot,
    build_night_ledger,
    pack_night,
)
from ...coordinator.peak_guard import (
    below_shed_trigger_w,
    clamp_import_command,
    slot_allowed_import_w,
)
from .balance import balance_hour, cost_hour, one_way, summarise_day
from .ev_retime import RECORDED, ChargerLimits, retime
from .hourly_day import HOURS, HourlyDay

if TYPE_CHECKING:
    from ...coordinator.battery_charge_scheduler import SchedulerDecision

#: the two models: SEM's real decisions every hour, or plain
#: self-consumption every hour (the pack covers the house and the car and
#: soaks up the surplus, nothing else)
MODEL_DECISIONS = "decisions"
MODEL_BALANCE = "balance"
MODELS = (MODEL_DECISIONS, MODEL_BALANCE)
ROUNDTRIP_DEFAULT = 0.92

#: what SEM's import rate is when the config has none (consts/core.py)
DEFAULT_IMPORT_RATE = 0.3387
DEFAULT_EXPORT_RATE = 0.075
#: an hour with less solar than this is still night (kWh)
SUNRISE_KWH = 0.05
#: when no hour of the day makes solar
DEFAULT_SUNRISE = 6

#: the default for the sink verdicts; left out of a day's reasons when a
#: caller gives them (``VerdictsAt``)
SINKS_OPEN = "every sink open (no house hold)"

#: Inputs an hour of statistics cannot give SEM — the default each takes.
DEFAULTS_TAKEN = (
    "plan gate: none in daytime (no live plan); at night the plan packed "
    "from this day's own hours",
    "arbitrage and forecast sell: none (never sells to the grid)",
    "spendable budget: what lies above the buffer (SEM's learned night is "
    "not in the statistics); no dynamic floor over it",
    "the pack feeds the car only down to the buffer, as SEM's clamp does",
    "battery permissions: none set (the install's legacy rules)",
    "export guard: off",
    "car plugged in only in hours it drew energy",
    "no grid-funded loads, no morning window, no battery boost",
    SINKS_OPEN,
    "night plan made once per day from that day's own forecast, house use "
    "and first SOC; the charge never more than the day needs; a negative "
    "price charges only in its own hours",
    "solar and house as recorded, closed on the grid and battery meters "
    "hour by hour; the car as recorded unless its mode is changed",
    "the share of the house the real pack left to the grid, learned from "
    "the run's own nights",
    "buying and selling inside one recorded hour kept as recorded",
    "forecast taken as recorded: no correction factor, not stale",
    "stored energy at the end of the run valued once, at the run's mean "
    "import rate",
    "a gap of up to two days bridged with the real pack's change; a longer "
    "gap starts again from the recorded level",
)

#: a gap of at most this many missing days keeps the stretch going
BRIDGE_MAX_DAYS = 2
#: the note of a day planned with its own solar as the forecast
FORECAST_PROXY_NOTE = ("no stored forecast — the day's own solar stood in "
                       "(perfect foresight)")

#: the coordinator's charge window and daytime hours (coordinator.py,
#: tariff_provider.get_charge_window_rate / get_next_daytime_rate). (#1566)
#: The charge side is the cheapest price step (``BREAK_EVEN_STEP_H``): one
#: hour on this hourly model.
CHARGE_WINDOW_H = 1
WINDOW_WITHIN_H = 12
DAYTIME = (7, 20)

Rate = Union[float, str]


@dataclass(frozen=True)
class SimParams:
    """The what-if. Rates are a flat number or ``"recorded"``."""

    capacity_kwh: float
    reserve_pct: float
    peak_limit_kw: Optional[float] = None
    import_rate: Rate = "recorded"
    export_rate: Rate = "recorded"
    max_charge_w: float = 5000.0
    max_discharge_w: float = 5000.0
    roundtrip: float = 0.92
    #: SEM's battery mode (``consts.battery_modes``); None = as configured
    battery_mode: Optional[str] = None
    #: the car's charge mode (``ev_retime.EV_MODE_CHOICES``); ``recorded``
    #: keeps the car's hours as they were
    ev_mode: str = RECORDED
    #: the recorded solar × this, hour by hour (more or fewer panels);
    #: clipped at the inverter's AC limit when the config has one
    pv_factor: float = 1.0
    #: may the pack feed the car? None = as the install does it; False =
    #: never (SEM's ``may_assist_ev`` off)
    battery_to_ev: Optional[bool] = None
    #: (#1559) the load manager's hysteresis while it sheds, else None:
    #: the live allowance never passes ``limit − hysteresis`` then
    shed_hysteresis_kw: Optional[float] = None

    @classmethod
    def from_config(cls, cfg: Mapping[str, Any], **changes: Any) -> "SimParams":
        """The install as configured, with ``changes`` on top."""
        peak = cfg.get("target_peak_limit")
        base = cls(
            capacity_kwh=float(saved_home_size(cfg) or 10.0),
            reserve_pct=reserve_soc_of(cfg),
            peak_limit_kw=float(peak) if peak else None,
            max_charge_w=float(cfg.get("battery_max_charge_power_w")
                               or cfg.get("battery_max_charge_power")
                               or 5000.0),
            max_discharge_w=float(cfg.get("battery_max_discharge_power")
                                  or 5000.0),
            roundtrip=float(cfg.get("battery_roundtrip_efficiency") or 0.92),
            shed_hysteresis_kw=(
                float(cfg.get("peak_hysteresis", DEFAULT_PEAK_HYSTERESIS) or 0.0)
                if cfg.get("load_management_enabled",
                           DEFAULT_LOAD_MANAGEMENT_ENABLED) else None),
        )
        return replace(base, **changes)


@dataclass
class SimState:
    """What carries from one simulated hour to the next."""

    soc_kwh: float
    #: SEM's sign: + charge, − discharge (W, the hour's mean)
    last_w: float = 0.0
    charge_w: float = 0.0
    discharge_w: float = 0.0
    grid_import_w: float = 0.0
    grid_export_w: float = 0.0
    #: forced ops SEM started and has not stopped (decide_battery #1066).
    #: False at the start: nothing was started.
    forced_charge: Optional[bool] = False
    forced_discharge: Optional[bool] = False
    scheduler_decision: Any = None
    plan: Optional[dict[str, Any]] = None


@dataclass(frozen=True)
class SimHour:
    """One hour's inputs, prices already resolved."""

    index: int
    start: datetime
    solar: float
    home: float
    ev: float
    import_rate: float
    export_rate: float
    #: share of a house deficit the real pack left to the grid (learned)
    uncovered: float = 0.0
    #: kWh the meter bought AND sold inside this recorded hour (kept)
    two_way: float = 0.0
    #: the car may take the pack only down to here (kWh); None = reserve.
    #: SEM clamps the car at the buffer (or tonight's floor) within
    #: seconds; an hour must not drain through it in one step.
    car_floor_kwh: Optional[float] = None


@dataclass
class DayResult:
    date: str
    tags: List[str]
    actual: Dict[str, float]
    simulated: Dict[str, float]
    actual_cost: float
    simulated_cost: float
    delta: float
    kwh_over_limit: float
    actual_kwh_over_limit: float
    start_soc_pct: Optional[float]
    end_soc_pct: Optional[float]
    indicative: bool
    indicative_reasons: List[str]
    stored_energy_value: float = 0.0
    hours: List[dict[str, Any]] = field(default_factory=list)
    modelled: bool = True
    #: the simulated pack at the end of the day (kWh) — the next day's start
    end_kwh: float = 0.0
    #: the real pack at the end of the day: last SOC × real capacity (kWh)
    recorded_end_kwh: Optional[float] = None
    #: the mean import rate of the day's hours
    mean_import_rate: float = 0.0
    #: the car under another charge mode: kWh placed in other hours, and
    #: kWh the mode could not place that day
    ev_moved_kwh: float = 0.0
    ev_not_delivered_kwh: float = 0.0
    #: what the undelivered kWh would cost from the grid at the day's mean
    #: import rate — counted in the net total, not in the day cost
    ev_not_delivered_value: float = 0.0
    #: the simulated pack at the start of the day (kWh)
    start_kwh: float = 0.0
    #: the real pack at the start of the day: first SOC × real capacity
    recorded_start_kwh: Optional[float] = None
    #: kWh the simulated pack took from the grid (forced charges)
    grid_charge_kwh: float = 0.0
    #: why the day came out as it did, in a few short lines — what a person
    #: reads to see why a day differs (night charge, restart, bridge …)
    story: List[str] = field(default_factory=list)
    #: what the simulated pack gained over the day more (+) than the real
    #: pack did (kWh), and that at the day's mean import rate × √round-trip:
    #: a sunny day that fills a bigger pack pays for it in export it did not
    #: sell, and the grey days after it spend it — this says so per day
    pack_change_kwh: float = 0.0
    pack_change_value: float = 0.0

    def as_dict(self) -> dict[str, Any]:
        return {
            "date": self.date, "tags": list(self.tags),
            "modelled": True,
            "actual": dict(self.actual), "simulated": dict(self.simulated),
            "actual_cost": self.actual_cost,
            "simulated_cost": self.simulated_cost, "delta": self.delta,
            "kwh_over_limit": self.kwh_over_limit,
            "actual_kwh_over_limit": self.actual_kwh_over_limit,
            "start_soc_pct": self.start_soc_pct,
            "end_soc_pct": self.end_soc_pct,
            "stored_energy_value": self.stored_energy_value,
            "ev_moved_kwh": self.ev_moved_kwh,
            "ev_not_delivered_kwh": self.ev_not_delivered_kwh,
            "ev_not_delivered_value": self.ev_not_delivered_value,
            "indicative": self.indicative,
            "indicative_reasons": list(self.indicative_reasons),
            "start_kwh": self.start_kwh, "end_kwh": self.end_kwh,
            "recorded_start_kwh": self.recorded_start_kwh,
            "recorded_end_kwh": self.recorded_end_kwh,
            "grid_charge_kwh": self.grid_charge_kwh,
            "story": list(self.story),
            "pack_change_kwh": self.pack_change_kwh,
            "pack_change_value": self.pack_change_value,
            "hours": [dict(h) for h in self.hours],
        }


def sim_config(cfg: Mapping[str, Any], params: SimParams) -> Dict[str, Any]:
    """The install's config with the what-if laid over it."""
    out = dict(cfg)
    # (#1518) a plain copy: the what-if's size below is the size
    old_cap = float(saved_home_size(cfg) or 0.0)
    usable = cfg.get("battery_usable_capacity_kwh")
    # Usable capacity keeps its share of the nameplate on a new size.
    share = (float(usable) / old_cap) if usable and old_cap > 0 else 0.95
    out.update({
        "battery_capacity_kwh": float(params.capacity_kwh),
        "battery_usable_capacity_kwh": float(params.capacity_kwh) * share,
        "battery_reserve_soc": float(params.reserve_pct),
        "battery_max_charge_power_w": float(params.max_charge_w),
        "battery_max_charge_power": float(params.max_charge_w),
        "battery_max_discharge_power": float(params.max_discharge_w),
        "battery_roundtrip_efficiency": float(params.roundtrip),
    })
    if params.battery_mode:
        out["battery_mode"] = str(params.battery_mode)
    if params.ev_mode and params.ev_mode != RECORDED:
        out["sim_ev_mode"] = str(params.ev_mode)
    if params.battery_to_ev is False:
        out["sim_no_battery_ev"] = True
    if params.peak_limit_kw:
        out["target_peak_limit"] = float(params.peak_limit_kw)
    else:
        out.pop("target_peak_limit", None)
    return out


def _allowed_w(params: SimParams) -> Optional[float]:
    """The hour's import allowance: the slot rule over one hour, capped
    as the live one is while the load manager sheds (#1559)."""
    if not params.peak_limit_kw:
        return None
    allowed = slot_allowed_import_w(float(params.peak_limit_kw), 0.0, 0.0,
                                    slot_s=3600.0)
    if allowed is not None and params.shed_hysteresis_kw is not None:
        allowed = min(float(allowed), below_shed_trigger_w(
            float(params.peak_limit_kw) * 1000.0, params.shed_hysteresis_kw))
    return allowed


def ev_mode_of(cfg: Mapping[str, Any]) -> str:
    """The charge mode of the install's (first) charger — the one the car
    used. ``sim_ev_mode`` in a what-if config wins."""
    mode = cfg.get("sim_ev_mode")
    if mode:
        return str(mode)
    for ch in cfg.get("ev_chargers") or []:
        if isinstance(ch, Mapping) and ch.get("charge_mode"):
            return str(ch["charge_mode"])
    return DEFAULT_EV_CHARGE_MODE


#: (#1614) The sink verdicts of one hour (``sink_verdicts.sink_verdicts``'s
#: result), from the hour and the state the hour starts with. The score
#: tool gives one to judge SEM with its price holds; nothing shipped does.
VerdictsAt = Callable[[SimHour, SimState], Mapping[str, Any]]


def synth_view(hour: SimHour, state: SimState, params: SimParams,
               cfg: Mapping[str, Any],
               verdicts_at: Optional[VerdictsAt] = None) -> BatteryView:
    """The ``BatteryView`` SEM would have built for this hour.

    ``cfg`` is already the what-if config (``sim_config``). ``verdicts_at``:
    the hour's sink verdicts; ``None`` leaves every sink open."""
    verdicts: Mapping[str, Any] = (
        {} if verdicts_at is None else verdicts_at(hour, state))
    cap = float(params.capacity_kwh)
    soc_pct = 100.0 * state.soc_kwh / cap if cap > 0 else 0.0
    home_w = hour.home * 1000.0
    ev_w = hour.ev * 1000.0
    ev_charging = hour.ev > 0.0
    # The car's consent to the pack (coordinator._ev_wants_pack): a car
    # plugged in on a charger in *Solar + battery*.
    wants_pack = (ev_charging and ev_mode_of(cfg) == "solar_plus_battery"
                  and not cfg.get("sim_no_battery_ev"))
    spend_on = bool(cfg.get("forecast_spending_enabled", False))
    # SEM's spendable budget rests on a learned night and a trusted
    # forecast an hour of statistics does not carry. Measured on PROD
    # (#1083 accuracy), the live pack fed the car whenever it stood above
    # the buffer — so the budget is what lies above the buffer, and no
    # dynamic floor is raised over it.
    buffer_kwh = cap * float(cfg.get("battery_buffer_soc", 70)) / 100.0
    spendable = max(0.0, state.soc_kwh - buffer_kwh) if (
        spend_on or wants_pack) else 0.0
    dyn_floor = None
    fleet = FleetContext(
        solar_w=hour.solar * 1000.0,
        home_w=home_w,
        battery_charge_w=state.charge_w,
        battery_discharge_w=state.discharge_w,
        battery_soc=soc_pct,
        battery_soc_known=True,
        grid_import_w=state.grid_import_w,
        grid_export_w=state.grid_export_w,
        battery_count=1,
        sink_verdicts=dict(verdicts),
        export_command=None,
        export_guard_enabled=False,
        battery_capacity_kwh=cap,
        buffer_soc=float(cfg.get("battery_buffer_soc", 70)),
        battery_assist_min_surplus_w=float(
            cfg.get("battery_assist_min_surplus", 1200)),
        peak_slot_allowed_w=_allowed_w(params),
        # The car is offered first; a forced charge takes what is left.
        peak_committed_w=ev_w,
        # A replay reads recorded hours: no input is dark, no residual clamped.
        inputs_degraded=False,
        dark_inputs=(),
        home_residual_clamped_w=0.0,
    )
    runtime = BatteryRuntime(
        battery_id="sim", last_known_soc=soc_pct, last_known_w=state.last_w,
        capacity_kwh=cap, available=True,
    )
    gate = None
    if state.plan is not None:
        gate = plan_gate(state.plan, "battery", hour.start)
    return BatteryView(
        runtime=runtime,
        config=cfg,
        fleet=fleet,
        charging_state="charging_active" if ev_charging else "idle",
        ev_charging=ev_charging,
        ev_connected=ev_charging,
        ev_wants_pack=wants_pack,
        home_consumption_w=home_w,
        scheduler_decision=state.scheduler_decision,
        plan_gate=gate,
        arbitrage_sell=None,
        forecast_sell=None,
        forecast_spending_enabled=spend_on,
        battery_spendable_kwh=spendable,
        dynamic_floor_pct=dyn_floor,
        battery_permissions=None,
        sink_verdicts=dict(verdicts),
        sem_forced_charge=state.forced_charge,
        sem_forced_discharge=state.forced_discharge,
    )


def _sunrise(day: HourlyDay) -> int:
    return next((h for h in range(HOURS) if day.solar[h] >= SUNRISE_KWH),
                DEFAULT_SUNRISE)


def scheduler_rates(hours: List[SimHour], trigger_hour: int = 21,
                    end_hour: Optional[int] = None) -> tuple[float, float, float]:
    """``(off_peak, peak, current)`` as the coordinator feeds the scheduler.

    off_peak: the cheapest ``CHARGE_WINDOW_H`` hour from the trigger hour
    (wrapping past midnight into this day's early hours) up to the night's
    end ``end_hour`` (#1566: the hours the night plan books), at most
    ``WINDOW_WITHIN_H`` hours. peak: mean of the ``DAYTIME`` hours.
    current: the trigger hour's price."""
    t = int(trigger_hour) % HOURS
    span = WINDOW_WITHIN_H
    if end_hour is not None:
        span = min(WINDOW_WITHIN_H,
                   (int(end_hour) - t) % HOURS or WINDOW_WITHIN_H)
    window = [hours[(t + i) % HOURS].import_rate for i in range(span)]
    cheapest = sorted(window)[:CHARGE_WINDOW_H]
    day = [h.import_rate for h in hours if DAYTIME[0] <= h.index < DAYTIME[1]]
    return (sum(cheapest) / len(cheapest), sum(day) / len(day),
            hours[t].import_rate)


def night_end(day: HourlyDay, cfg: Mapping[str, Any]) -> int:
    """The first hour that is no longer night: sunrise (the first hour with
    solar), but never later than ``night_latest_end`` — SEM's own night
    window (``time_manager.get_night_window``). A day whose solar counter
    read nothing all morning must not stretch the night, and the forced
    night charge with it, into the day."""
    try:
        latest = int(float(cfg.get("night_latest_end",
                                   DEFAULT_NIGHT_LATEST_END)))
    except (TypeError, ValueError):
        latest = int(DEFAULT_NIGHT_LATEST_END)
    return max(1, min(_sunrise(day), latest))


def day_need_kwh(hours: List["SimHour"]) -> float:
    """What the day asks of the pack (AC kWh): the deepest the house draws
    below the midnight level before the sun gives it back. A grey day: its
    whole house; a sunny day: the hours before the surplus starts."""
    level = deepest = 0.0
    for h in hours:
        level += h.solar - h.home
        deepest = min(deepest, level)
    return -deepest


def _scheduler(cfg: Mapping[str, Any]) -> tuple[BatteryChargeScheduler, SchedulerConfig]:
    sched_cfg = SchedulerConfig.from_config(dict(cfg))
    return BatteryChargeScheduler(None, sched_cfg), sched_cfg  # type: ignore[arg-type]  # the replay has no Home Assistant; the planning part never asks it


def negative_price_decision(hour: "SimHour", soc_kwh: float,
                            params: SimParams, cfg: Mapping[str, Any]) -> Any | None:
    """SEM's negative-price charge for one night hour, or None.

    Live SEM re-evaluates every 30 minutes with the price of that moment
    (``coordinator._maybe_run_scheduler_evaluation``), so the override
    holds only while the price IS below 0. Each hour asks for itself; the
    charge is still bounded by the pack's room and power in ``_dispatch``."""
    if hour.import_rate >= 0:
        return None
    if not cfg.get("battery_charge_scheduler_enabled", False):
        return None
    sched, sched_cfg = _scheduler(cfg)
    if not sched_cfg.force_charge_on_negative_price:
        return None
    cap = float(params.capacity_kwh)
    decision = sched.evaluate(
        current_soc=100.0 * soc_kwh / cap if cap > 0 else 0.0,
        forecast_tomorrow_kwh=0.0, expected_consumption_kwh=0.0,
        off_peak_rate=hour.import_rate, peak_rate=hour.import_rate,
        current_price=hour.import_rate)
    return decision if getattr(decision, "price_forced", False) else None


def cap_deficit(decision: SchedulerDecision | None, need_kwh: float, soc_kwh: float, floor_kwh: float,
                sched_cfg: SchedulerConfig, eff: float) -> SchedulerDecision | None:
    """The scheduler's verdict with its deficit cut to what the day needs.

    ``need_kwh`` is the day's draw on the pack (AC, ``day_need_kwh``); the
    pack must hold ``need / eff`` above its floor, and holds ``soc − floor``
    already. Real SEM plans its deficit from a learned house use and no
    pack size; replayed from the day's own hours the deficit must not grow
    with the pack, or a 115 kWh pack buys a night charge the day never
    uses (bug class 158)."""
    if decision is None:
        return None
    if getattr(getattr(decision, "state", None), "value", None) != "scheduled":
        return decision
    if getattr(decision, "price_forced", False):
        return decision
    room = max(0.0, need_kwh / max(eff, 1e-9) - max(0.0, soc_kwh - floor_kwh))
    deficit = float(getattr(decision, "deficit_kwh", 0.0) or 0.0)
    if deficit <= room:
        return decision
    if room < float(sched_cfg.min_deficit_kwh):
        # CAUSE: `room` is computed three lines up from this day's own need
        # and the pack's level, and this branch is `room < min_deficit_kwh`.
        return replace(decision, state=SchedulerState.NOT_NEEDED,
                       deficit_kwh=room,
                       reason=f"the day needs {room:.1f} kWh more than the "
                              "pack holds — below the threshold")
    usable = float(sched_cfg.battery_usable_capacity_kwh or 0.0)
    cap = float(sched_cfg.battery_capacity_kwh or 0.0)
    soc_pct = 100.0 * soc_kwh / cap if cap > 0 else 0.0
    target = min(float(sched_cfg.max_target_soc),
                 soc_pct + (100.0 * room / usable if usable > 0 else 0.0))
    return replace(decision, deficit_kwh=room, target_soc=target,
                   reason=f"charge {room:.1f} kWh — what the day needs")


def plan_night(day: HourlyDay, hours: List[SimHour], soc_kwh: float,
               params: SimParams, cfg: Mapping[str, Any], *,
               forecast_kwh: Optional[float] = None,
               end_hour: Optional[int] = None) -> tuple[Any, ...]:
    """SEM's scheduler and night packer for the night the day starts with.

    ``forecast_kwh``: the forecast the plan uses (the day's own, or its
    solar as a proxy); None = the day's stored one. ``end_hour``: the
    night's end (``night_end``). Returns ``(scheduler_decision,
    plan_dict)``, both None when the install has night charging off."""
    if not cfg.get("battery_charge_scheduler_enabled", False):
        return None, None
    sched, sched_cfg = _scheduler(cfg)
    end = night_end(day, cfg) if end_hour is None else int(end_hour)
    off_peak, peak, current = scheduler_rates(hours, sched_cfg.trigger_hour,
                                              end_hour=end)
    cap = float(params.capacity_kwh)
    forecast = day.forecast_kwh if forecast_kwh is None else forecast_kwh
    floor_kwh = cap * float(params.reserve_pct) / 100.0
    decision = sched.evaluate(
        current_soc=100.0 * soc_kwh / cap if cap > 0 else 0.0,
        forecast_tomorrow_kwh=float(forecast or 0.0),
        expected_consumption_kwh=day.total("home"),
        off_peak_rate=off_peak,
        peak_rate=peak,
        correction_factor=1.0,
        forecast_available=forecast is not None,
        # A negative price is answered hour by hour
        # (``negative_price_decision``): the evening's one price must not
        # stand for the whole night.
        current_price=max(0.0, current),
    )
    decision = cast("SchedulerDecision", cap_deficit(decision, day_need_kwh(hours), soc_kwh, floor_kwh,
                           sched_cfg, one_way(params.roundtrip)))
    peak_w = float(params.peak_limit_kw or 0.0) * 1000.0
    slots = [LedgerSlot(start=h.start, end=h.start + timedelta(hours=1),  # NO-PEAK-WALK: no peak hold below (#1362)
                        price=h.import_rate, home_w=h.home * 1000.0)
             for h in hours[:max(1, end)]]
    ledger = build_night_ledger(
        slots, soc_kwh=soc_kwh, floor_kwh=floor_kwh,
        max_discharge_w=float(params.max_discharge_w), peak_limit_w=peak_w,
        # (#1377) the projection is capped at the pack, as in the coordinator
        capacity_kwh=float(params.capacity_kwh or 0.0))
    demands = []
    deficit = float(getattr(decision, "deficit_kwh", 0.0) or 0.0)
    # The coordinator's own battery demand (coordinator.py, #638).
    if deficit > 0.1:
        demands.append(Demand(
            id="battery", kind="battery", energy_kwh=deficit,
            max_power_w=float(params.max_charge_w), source="grid",
            # (#1362) no grid hour dearer than the break-even, as live
            max_price=getattr(decision, "max_charge_price", None)))
    packed = pack_night(demands, ledger, floor_kwh=floor_kwh,
                        max_discharge_w=float(params.max_discharge_w),
                        peak_limit_w=peak_w)
    plan = {
        "computed_at": hours[0].start.isoformat(),
        "demands": [{"id": r.demand_id, "status": r.status}
                    for r in packed.results],
        "slots": [{"start": s.start.isoformat(), "end": s.end.isoformat()}
                  for s in ledger],
        "blocks": [{"id": a.demand_id, "start": a.start.isoformat(),
                    "end": a.end.isoformat(), "power_w": a.power_w}
                   for a in packed.allocations],
    }
    return decision, plan


@dataclass
class _Flow:
    grid_import: float = 0.0
    grid_export: float = 0.0
    battery_charge: float = 0.0
    battery_discharge: float = 0.0
    #: the part of ``battery_charge`` that came from the grid
    grid_charge: float = 0.0
    #: (#1216) the part of ``grid_export`` the pack sold
    battery_export: float = 0.0


def _self_consume(hour: SimHour, soc: float, floor_kwh: float, cap: float,
                  eff: float, params: SimParams, limit_kwh: float) -> _Flow:
    """The pack covers the house and car and soaks up the surplus.

    The sun serves the house first, then the car. The house may take the
    pack to ``floor_kwh``; the car only to ``hour.car_floor_kwh``."""
    net = hour.solar - hour.home - hour.ev
    f = _Flow()
    if net >= 0:
        room_ac = max(0.0, cap - soc) / eff
        f.battery_charge = min(net, params.max_charge_w / 1000.0, room_ac)
        f.grid_export = net - f.battery_charge
        return f
    need = -net
    house_need = min(need, max(0.0, hour.home - hour.solar))
    car_need = need - house_need
    keep = 1.0 - hour.uncovered       # the real pack never covered all
    max_dis = min(params.max_discharge_w / 1000.0, max(0.0, limit_kwh))
    dis_house = min(house_need * keep, max_dis,
                    max(0.0, soc - floor_kwh) * eff)
    car_floor = floor_kwh if hour.car_floor_kwh is None else max(
        floor_kwh, hour.car_floor_kwh)
    left = soc - dis_house / eff
    dis_car = min(car_need * keep, max(0.0, max_dis - dis_house),
                  max(0.0, left - car_floor) * eff)
    f.battery_discharge = dis_house + dis_car
    f.grid_import = need - f.battery_discharge
    return f


def car_floor_kwh(view: BatteryView, cfg: Mapping[str, Any],
                  cap: float) -> Optional[float]:
    """Where SEM stops the pack feeding the car (decide_battery's EV clamp):
    the buffer, or tonight's floor when higher. None when the protection
    is off (the car may go to the reserve)."""
    if not bool(cfg.get("battery_discharge_protection_enabled", True)):
        return None
    floor = float(getattr(view.fleet, "buffer_soc", 70.0) or 0.0)
    dyn = getattr(view, "dynamic_floor_pct", None)
    if dyn is not None:
        floor = max(floor, float(dyn))
    return cap * floor / 100.0


def _dispatch(decision: BatteryDecision, hour: SimHour, soc: float,
              params: SimParams) -> tuple[_Flow, Optional[str]]:
    """Let the hour's energy follow the decision.

    Returns ``(flow, note)``; ``note`` names an hour the model could not
    follow exactly."""
    cap = float(params.capacity_kwh)
    eff = one_way(params.roundtrip)
    reserve_kwh = cap * float(params.reserve_pct) / 100.0
    intent = decision.intent
    inf = float("inf")
    if intent in (BatteryIntent.NORMAL, BatteryIntent.OFF,
                  BatteryIntent.STOP_FORCE_CHARGE,
                  BatteryIntent.STOP_FORCE_DISCHARGE):
        return _self_consume(hour, soc, reserve_kwh, cap, eff, params, inf), None
    if intent is BatteryIntent.LIMIT_DISCHARGE:
        return _self_consume(hour, soc, reserve_kwh, cap, eff, params,
                             float(decision.discharge_limit_w) / 1000.0), None
    if intent is BatteryIntent.FORCE_CHARGE:
        target = float(decision.target_soc or 100.0)
        top_kwh = cap * min(100.0, target) / 100.0
        room_ac = max(0.0, top_kwh - soc) / eff
        want = min(float(decision.charge_power_w) / 1000.0,
                   params.max_charge_w / 1000.0, room_ac)
        surplus = max(0.0, hour.solar - hour.home - hour.ev)
        house_import = max(0.0, hour.home + hour.ev - hour.solar)
        from_sun = min(want, surplus)
        from_grid = want - from_sun
        allowed = _allowed_w(params)
        if allowed is not None and from_grid > 0:
            grid_w, _ = clamp_import_command(
                from_grid * 1000.0, allowed, house_import * 1000.0, 0.0)
            from_grid = grid_w / 1000.0
        f = _Flow(battery_charge=from_sun + from_grid,
                  grid_import=house_import + from_grid,
                  grid_export=surplus - from_sun, grid_charge=from_grid)
        return f, None
    if intent is BatteryIntent.FORCE_DISCHARGE:
        floor_kwh = cap * max(float(params.reserve_pct),
                              float(decision.floor_soc or 0.0)) / 100.0
        dis = min(float(decision.discharge_power_w) / 1000.0,
                  params.max_discharge_w / 1000.0,
                  max(0.0, soc - floor_kwh) * eff)
        net = hour.solar - hour.home - hour.ev
        if net >= 0:
            return _Flow(battery_discharge=dis, grid_export=net + dis,
                         battery_export=dis), None
        need = -net
        return _Flow(battery_discharge=dis,
                     grid_import=max(0.0, need - dis),
                     grid_export=max(0.0, dis - need),
                     battery_export=max(0.0, dis - need)), None
    note = f"intent {getattr(intent, 'value', intent)} run as normal"  # type: ignore[unreachable]  # every intent is answered above; this line is for a new one
    return _self_consume(hour, soc, reserve_kwh, cap, eff, params, inf), note


def _rate(choice: Rate, recorded: Optional[float], flat: float) -> tuple[float, bool]:
    """``(rate, was_missing)`` for one hour."""
    if choice != "recorded":
        return float(choice), False
    if recorded is None:
        return float(flat), True
    return float(recorded), False


def _over(import_kwh: float, params: SimParams) -> float:
    if not params.peak_limit_kw:
        return 0.0
    return max(0.0, import_kwh - float(params.peak_limit_kw))


def real_capacity_kwh(cfg: Mapping[str, Any], params: SimParams) -> float:
    """The install's real pack size — what the recorded SOC % is a share of."""
    try:
        cap = float(saved_home_size(cfg) or 0.0)
    except (TypeError, ValueError):
        cap = 0.0
    return cap if cap > 0 else float(params.capacity_kwh)


def stored_energy_value(sim_end_kwh: float, recorded_end_kwh: Optional[float],
                        mean_import_rate: float,
                        roundtrip: float = ROUNDTRIP_DEFAULT) -> float:
    """What the simulated pack holds more (+) or less (−) than the real one
    at the end of a run, in money: the kWh it gives back at the plug
    (× √round-trip) at the run's mean import rate. 0 without a record."""
    if recorded_end_kwh is None:
        return 0.0
    return ((float(sim_end_kwh) - float(recorded_end_kwh))
            * one_way(roundtrip) * float(mean_import_rate))


#: the real pack could cover the house when its SOC stood this far (points)
#: above the install's reserve; only such hours teach the uncovered share
UNCOVERED_MARGIN_PCT = 5.0
#: the uncovered share is never taken above this (a day of grid charging
#: is no control margin)
UNCOVERED_MAX = 0.5
#: a day must have this much (kWh) of coverable night deficit to teach
UNCOVERED_MIN_KWH = 1.0


def uncovered_sums(day: HourlyDay, real_reserve_pct: float) -> tuple[float, float]:
    """``(grid kWh, deficit kWh)`` over the day's night hours where the real
    pack had energy to give (SOC above reserve + margin), no car drew and
    the meter sold nothing: how much of the house the real pack left to the
    grid. A real inverter holds a small import and is late on every step;
    an hourly model that covers 100 % is too good (PROD summer: 5–17 %)."""
    grid = deficit = 0.0
    for h in range(HOURS):
        soc = day.soc_pct[h]
        if soc is None or soc <= real_reserve_pct + UNCOVERED_MARGIN_PCT:
            continue
        if day.solar[h] >= SUNRISE_KWH or day.ev[h] > 0.01:
            continue
        if (day.grid_export[h] > 0.02
                or day.battery_charge[h] > day.battery_discharge[h]):
            continue
        need = day.home[h]
        if need <= 0.05:
            continue
        grid += min(day.grid_import[h], need)
        deficit += need
    return grid, deficit


def uncovered_share(grid: float, deficit: float) -> float:
    if deficit < UNCOVERED_MIN_KWH:
        return 0.0
    return max(0.0, min(UNCOVERED_MAX, grid / deficit))


def recorded_kwh(soc_pct: Optional[float], real_cap: float) -> Optional[float]:
    return None if soc_pct is None else real_cap * float(soc_pct) / 100.0


def stretch_start_kwh(recorded: Optional[float], params: SimParams,
                      cfg: Mapping[str, Any]) -> Optional[float]:
    """Where the simulated pack starts a stretch, from the real pack's kWh.

    The same kWh as the real pack (at most the new capacity) — no free
    energy. When the what-if keeps a bigger reserve than the real pack did,
    that difference is filled on top: the real pack's reserve was full too,
    and a reserve is never spent, so a bigger pack must not spend its first
    sunny hours (or the grid) filling it. Measured on PROD (#1083): every
    day after a gap came out 4–5 dearer with a 115 kWh pack because its
    23 kWh reserve started 17 kWh short. A real pack below its own reserve
    stays where it was. None without a recorded SOC."""
    if recorded is None:
        return None
    cap = float(params.capacity_kwh)
    real_cap = real_capacity_kwh(cfg, params)
    real_floor = real_cap * reserve_soc_of(cfg) / 100.0
    floor = cap * float(params.reserve_pct) / 100.0
    start = float(recorded)
    if start >= real_floor and floor > real_floor:
        start += floor - real_floor
    return min(cap, max(0.0, start))


def simulate_day(day: HourlyDay, params: SimParams,
                 cfg: Mapping[str, Any], *,
                 start_kwh: Optional[float] = None,
                 model: str = MODEL_DECISIONS,
                 uncovered: Optional[float] = None,
                 verdicts_at: Optional[VerdictsAt] = None) -> DayResult:
    """Replay one day hour by hour through ``decide_battery``.

    ``start_kwh``: the pack as the day before left it (a chained run);
    ``None`` starts a stretch from the recorded SOC (``stretch_start_kwh``).
    ``model``: ``MODEL_DECISIONS`` (SEM's real decisions) or
    ``MODEL_BALANCE`` (plain self-consumption every hour).
    ``uncovered``: the share of a house deficit the real pack left to the
    grid (``uncovered_share``); ``None`` learns it from this day alone.
    ``verdicts_at``: each hour's sink verdicts (``VerdictsAt``); ``None``
    leaves every sink open."""
    if model not in MODELS:
        raise ValueError(f"unknown model {model!r}")
    if uncovered is None:
        uncovered = uncovered_share(*uncovered_sums(day, reserve_soc_of(cfg)))
    reasons: List[str] = [r for r in DEFAULTS_TAKEN
                          if verdicts_at is None or r != SINKS_OPEN]
    marks: List[str] = []
    story: List[str] = []
    the_cfg = sim_config(cfg, params)
    flat_in = float(cfg.get("electricity_import_rate") or DEFAULT_IMPORT_RATE)
    flat_out = float(cfg.get("electricity_export_rate")  # type: ignore[arg-type]  # asked for None on the next line
                     if cfg.get("electricity_export_rate") is not None
                     else DEFAULT_EXPORT_RATE)
    midnight = datetime.combine(_date.fromisoformat(day.date),
                                datetime.min.time())
    pv = max(0.0, float(params.pv_factor or 0.0))
    ac_limit = float(cfg.get("inverter_ac_limit_w") or 0.0) / 1000.0
    hours: List[SimHour] = []
    price_missing = False
    clipped = 0.0
    for h in range(HOURS):
        rin, miss_in = _rate(params.import_rate, day.import_rate[h], flat_in)
        rout, miss_out = _rate(params.export_rate, day.export_rate[h], flat_out)
        price_missing = price_missing or miss_in or miss_out
        solar = day.solar[h]
        if pv != 1.0:
            solar *= pv
            if ac_limit > 0 and solar > max(ac_limit, day.solar[h]):
                # more panels on the same inverter: the AC side caps the hour
                cut = max(ac_limit, day.solar[h])
                clipped += solar - cut
                solar = cut
        hours.append(SimHour(
            index=h, start=midnight + timedelta(hours=h),
            solar=solar, home=day.home[h], ev=day.ev[h],
            import_rate=rin, export_rate=rout, uncovered=float(uncovered),
            two_way=min(day.grid_import[h], day.grid_export[h])))
    if pv != 1.0:
        story.append(f"solar × {pv:.2f}"
                     + (f", {clipped:.1f} kWh cut at the inverter limit"
                        if clipped > 0.05 else ""))
    retimed = retime(params.ev_mode, day.ev, [x.solar for x in hours],
                     day.home, [x.import_rate for x in hours],
                     ChargerLimits.from_config(cfg))
    if retimed.ev != list(day.ev):
        hours = [replace(x, ev=retimed.ev[x.index]) for x in hours]
    if retimed.not_delivered_kwh > 0.01:
        marks.append(f"the car's mode could not place "
                     f"{retimed.not_delivered_kwh:.1f} kWh this day — "
                     "not delivered")
    if price_missing:
        marks.append("a price hour was not recorded — the flat rate stands in")
    if any(s is None for s in day.soc_pct):
        marks.append("a SOC hour was not recorded")
    if day.missing_hours:
        marks.append(f"{len(day.missing_hours)} hour(s) missing in the "
                     "recorder — counted as 0")
    marks.extend(day.notes)
    if day.gap:
        marks.append("the day carries the gap tag")
    if day.counters_disagree:
        story.append("a counter jumped this day — closed on the meters")

    cap = float(params.capacity_kwh)
    eff = one_way(params.roundtrip)
    reserve_kwh = cap * float(params.reserve_pct) / 100.0
    real_cap = real_capacity_kwh(cfg, params)
    recorded_start = recorded_kwh(day.first_soc(), real_cap)
    if start_kwh is not None:
        soc = min(cap, max(0.0, float(start_kwh)))
    else:
        first = stretch_start_kwh(recorded_start, params, cfg)
        if first is None:
            soc = reserve_kwh
            marks.append("no SOC recorded — the pack starts at its reserve")
        else:
            soc = first
            if soc < reserve_kwh:
                # no free energy: the pack starts where the real one was and
                # may not go lower — it only charges until it is above
                marks.append("the recorded start SOC is below the new "
                             "reserve — the pack starts there")
        story.append(f"starts from the recorded level: {soc:.1f} kWh")
    start_soc = soc
    state = SimState(soc_kwh=soc)
    end_hour = night_end(day, the_cfg)
    forecast = day.forecast_kwh
    if forecast is None and the_cfg.get("battery_charge_scheduler_enabled"):
        forecast = sum(x.solar for x in hours)
        story.append(FORECAST_PROXY_NOTE)
    elif forecast is not None and pv != 1.0:
        forecast *= pv
    sched, plan = plan_night(day, hours, soc, params, the_cfg,
                             forecast_kwh=forecast, end_hour=end_hour)

    actual_rows: List[dict[str, Any]] = []
    sim_rows: List[dict[str, Any]] = []
    night_grid = night_cost = neg_grid = 0.0
    for hour in hours:
        h = hour.index
        night = h < end_hour
        hour_sched = sched if night else None
        if night and model == MODEL_DECISIONS:
            neg = negative_price_decision(hour, state.soc_kwh, params, the_cfg)
            if neg is not None:
                hour_sched = neg
        state.scheduler_decision = hour_sched
        state.plan = plan if night else None
        view = synth_view(hour, state, params, the_cfg, verdicts_at)
        if model == MODEL_DECISIONS:
            decision = decide_battery(view)
            if decision.intent is not BatteryIntent.OFF:
                # SEM's EV clamp — hands-off (``off``) has none
                hour = replace(hour,
                               car_floor_kwh=car_floor_kwh(view, the_cfg, cap))
        else:
            decision = _BALANCE_DECISION
        if params.battery_to_ev is False:
            # the pack never feeds the car (``may_assist_ev`` off)
            hour = replace(hour, car_floor_kwh=cap)
        flow, note = _dispatch(decision, hour, state.soc_kwh, params)
        # The meter bought and sold inside the recorded hour (a cloud, a
        # kettle): an hourly balance nets that away. It stays as recorded.
        flow.grid_import += hour.two_way
        flow.grid_export += hour.two_way
        if note:
            marks.append(f"{hour.start:%H}:00 {note}")
        if flow.grid_charge > 0:
            if hour.import_rate < 0:
                neg_grid += flow.grid_charge
            else:
                night_grid += flow.grid_charge
                night_cost += flow.grid_charge * hour.import_rate
        soc_start = state.soc_kwh
        soc_end = (soc_start + flow.battery_charge * eff
                   - flow.battery_discharge / eff)
        soc_end = min(cap, max(0.0, soc_end))
        bal = balance_hour(
            solar=hour.solar, grid_import=flow.grid_import,
            grid_export=flow.grid_export, battery_charge=flow.battery_charge,
            battery_discharge=flow.battery_discharge, ev=hour.ev,
            roundtrip=params.roundtrip)
        cost = cost_hour(flow.grid_import, flow.grid_export, hour.import_rate,
                         export_rate=hour.export_rate, home_kwh=hour.home,
                         ev_kwh=hour.ev, solar_kwh=hour.solar)
        sim_rows.append({
            "hour": h, "intent": decision.intent.value,
            "reason": decision.reason,
            "soc_start_pct": round(100.0 * soc_start / cap, 6) if cap else None,
            "soc_end_pct": round(100.0 * soc_end / cap, 6) if cap else None,
            "solar": hour.solar, "home": bal.home_kwh, "ev": hour.ev,
            "grid_import": flow.grid_import, "grid_export": flow.grid_export,
            # (#1216) split only where the actual side can split too
            "grid_export_battery": (flow.battery_export if day.sale_known
                                    else 0.0),
            "battery_charge": flow.battery_charge,
            "battery_discharge": flow.battery_discharge,
            "grid_charge": flow.grid_charge,
            "loss_kwh": bal.loss_kwh,
            "over_limit_kwh": _over(flow.grid_import, params),
            "import_rate": hour.import_rate, "export_rate": hour.export_rate,
            "indicative": note or (
                "missing in the recorder" if h in day.missing_hours else None),
            **cost.as_dict(),
        })
        rec = day.flows(h)
        rec_cost = cost_hour(rec["grid_import"], rec["grid_export"],
                             hour.import_rate,
                             export_rate=hour.export_rate,
                             home_kwh=rec["home"], ev_kwh=rec["ev"],
                             solar_kwh=rec["solar"])
        actual_rows.append({**rec, "over_limit_kwh": _over(rec["grid_import"], params),
                            # (#1216) the real pack's sale, from its sensor
                            "grid_export_battery": day.sale(h),
                            **rec_cost.as_dict()})
        # Carry the hour into the next one.
        state.soc_kwh = soc_end
        state.charge_w = flow.battery_charge * 1000.0
        state.discharge_w = flow.battery_discharge * 1000.0
        state.last_w = state.charge_w - state.discharge_w
        state.grid_import_w = flow.grid_import * 1000.0
        state.grid_export_w = flow.grid_export * 1000.0
        intent = decision.intent
        if intent is BatteryIntent.FORCE_CHARGE:
            state.forced_charge = True
        elif intent is BatteryIntent.STOP_FORCE_CHARGE:
            state.forced_charge = False
        elif intent is BatteryIntent.FORCE_DISCHARGE:
            state.forced_discharge = True
        elif intent is BatteryIntent.STOP_FORCE_DISCHARGE:
            state.forced_discharge = False

    if night_grid > 0.05:
        story.append(f"charge from grid {night_grid:.1f} kWh at "
                     f"{night_cost / night_grid:.2f}")
    if neg_grid > 0.05:
        story.append(f"charge at a negative price {neg_grid:.1f} kWh")
    if sched is not None and getattr(sched, "deficit_kwh", cast(Any, 0)) and str(
            getattr(sched, "reason", "")).endswith("what the day needs"):
        story.append("night charge cut to what the day needs")
    if retimed.not_delivered_kwh > 0.01:
        story.append(f"car {retimed.not_delivered_kwh:.1f} kWh not delivered")
    actual = summarise_day(actual_rows)
    simulated = summarise_day(sim_rows)
    actual_cost = round(actual["net_cost"], 4)
    simulated_cost = round(simulated["net_cost"], 4)
    last = next((x for x in reversed(day.soc_pct) if x is not None), None)
    recorded_end = recorded_kwh(last, real_cap)
    mean_rate = sum(h.import_rate for h in hours) / len(hours)
    change = 0.0
    if recorded_start is not None and recorded_end is not None:
        change = (state.soc_kwh - start_soc) - (recorded_end - recorded_start)
    return DayResult(
        pack_change_kwh=round(change, 4),
        pack_change_value=round(change * eff * mean_rate, 4),
        date=day.date, tags=list(day.tags),
        actual=actual, simulated=simulated,
        actual_cost=actual_cost, simulated_cost=simulated_cost,
        delta=round(simulated_cost - actual_cost, 4),
        end_kwh=state.soc_kwh,
        start_kwh=start_soc,
        recorded_start_kwh=recorded_start,
        grid_charge_kwh=round(night_grid + neg_grid, 4),
        story=story,
        ev_moved_kwh=round(retimed.moved_kwh, 4),
        ev_not_delivered_kwh=round(retimed.not_delivered_kwh, 4),
        ev_not_delivered_value=round(retimed.not_delivered_kwh * mean_rate, 4),
        recorded_end_kwh=recorded_end,
        mean_import_rate=mean_rate,
        kwh_over_limit=round(simulated["over_limit_kwh"], 6),
        actual_kwh_over_limit=round(actual["over_limit_kwh"], 6),
        start_soc_pct=round(100.0 * start_soc / cap, 3) if cap else None,
        end_soc_pct=round(100.0 * state.soc_kwh / cap, 3) if cap else None,
        indicative=bool(marks),
        indicative_reasons=marks + reasons,
        hours=sim_rows,
    )


#: the plain model's answer every hour
_BALANCE_DECISION = BatteryDecision(
    battery_id="sim", intent=BatteryIntent.NORMAL,
    reason="plain self-consumption (balance model)")


@dataclass
class PeriodResult:
    """A chained run: the days, and the pack's end valued once."""

    days: List[DayResult]
    #: per stretch: (what the simulated pack gained − what the real pack
    #: gained) × √round-trip × the stretch's mean import rate, summed; below
    #: 0 the simulated pack ended emptier than the real one
    stored_energy_value: float = 0.0
    #: kWh the simulated pack gained more (+) than the real one, summed over
    #: the stretches — a sum, so it may be larger than the pack itself
    stored_energy_kwh: float = 0.0
    #: how many stretches the run fell into (a gap of more than
    #: ``BRIDGE_MAX_DAYS`` days starts a new one)
    stretches: int = 0


def days_between(prev_date: Optional[str], date: str) -> Optional[int]:
    if not prev_date:
        return None
    return (_date.fromisoformat(date) - _date.fromisoformat(prev_date)).days


def consecutive(prev_date: Optional[str], date: str) -> bool:
    """Is ``date`` the day after ``prev_date``?"""
    return days_between(prev_date, date) == 1


def bridges(prev_date: Optional[str], date: str) -> bool:
    """Does ``date`` continue the stretch ``prev_date`` ended — the next
    day, or after at most ``BRIDGE_MAX_DAYS`` missing days?"""
    n = days_between(prev_date, date)
    return n is not None and 1 <= n <= BRIDGE_MAX_DAYS + 1


class PeriodChain:
    """Walk days one at a time, carrying the pack. One day resident: the
    job feeds a day, keeps the small result, drops the day.

    A day after a gap of more than ``BRIDGE_MAX_DAYS`` missing days starts
    a new stretch from its recorded SOC; the stretch that ended is valued
    then. A shorter gap is bridged: the pack keeps its level, moved by what
    the real pack gained or lost over the missing days (the house used the
    pack those days too; the real pack's change is the one measure of it).

    The value of a stretch compares what each pack GAINED: (sim end − sim
    start) − (real end − real start). A stretch start that fills a bigger
    reserve, or clips to a smaller pack, is no gain and no loss; the same
    holds for a bridge that the pack's size had to clip."""

    def __init__(self, params: SimParams, cfg: Mapping[str, Any],
                 model: str = MODEL_DECISIONS,
                 verdicts_at: Optional[VerdictsAt] = None) -> None:
        self.params = params
        self.cfg = cfg
        self.model = model
        self.verdicts_at = verdicts_at
        self._prev: Optional[DayResult] = None
        self._rates: List[float] = []
        #: sim kWh − real kWh that no simulated decision made: the stretch
        #: start and the bridges (never valued)
        self._offset = 0.0
        self._valued = True
        self.stored_energy_value = 0.0
        self.stored_energy_kwh = 0.0
        self.stretches = 0
        #: the uncovered share, learned over every day seen so far
        self._unc_grid = 0.0
        self._unc_deficit = 0.0

    def _close(self) -> None:
        prev = self._prev
        if (prev is None or prev.recorded_end_kwh is None or not self._rates
                or not self._valued):
            return
        rate = sum(self._rates) / len(self._rates)
        gained = prev.end_kwh - self._offset
        self.stored_energy_kwh += gained - prev.recorded_end_kwh
        self.stored_energy_value += stored_energy_value(
            gained, prev.recorded_end_kwh, rate, self.params.roundtrip)

    def _bridge_start(self, prev: DayResult, day: HourlyDay) -> tuple[float, int]:
        """The pack after the missing days: its level, moved by the real
        pack's change over them. Returns ``(start_kwh, missing_days)``."""
        missing = days_between(prev.date, day.date) - 1  # type: ignore[operator]  # a stored day has its date
        start = prev.end_kwh
        if missing <= 0:
            return start, 0
        real_cap = real_capacity_kwh(self.cfg, self.params)
        rec_now = recorded_kwh(day.first_soc(), real_cap)
        moved = 0.0
        if rec_now is not None and prev.recorded_end_kwh is not None:
            moved = rec_now - prev.recorded_end_kwh
        cap = float(self.params.capacity_kwh)
        want = prev.end_kwh + moved
        start = min(cap, max(0.0, want))
        # the real pack moved ``moved``; whatever the size clipped is no
        # simulated gain or loss
        self._offset += start - want
        return start, missing

    def add(self, day: HourlyDay) -> DayResult:
        prev = self._prev
        start = None
        missing = 0
        if prev is not None and bridges(prev.date, day.date):
            start, missing = self._bridge_start(prev, day)
        else:
            self._close()
            self._rates = []
            self._offset = 0.0
            self._valued = True
            self.stretches += 1
        g, d = uncovered_sums(day, reserve_soc_of(self.cfg))
        self._unc_grid += g
        self._unc_deficit += d
        res = simulate_day(day, self.params, self.cfg, start_kwh=start,
                           model=self.model,
                           uncovered=uncovered_share(self._unc_grid,
                                                     self._unc_deficit),
                           verdicts_at=self.verdicts_at)
        if start is None:
            if res.recorded_start_kwh is None:
                # no record to compare with: the stretch is not valued
                self._valued = False
            else:
                self._offset = res.start_kwh - res.recorded_start_kwh
        if missing:
            res.story.insert(0, f"{missing} missing day(s) bridged — the pack "
                                "carried its level")
        self._rates.append(res.mean_import_rate)
        self._prev = res
        return res

    def finish(self) -> float:
        """Value the last stretch; returns the run's stored-energy value."""
        self._close()
        self._prev = None
        return self.stored_energy_value


def simulate_period(days: List[HourlyDay], params: SimParams,
                    cfg: Mapping[str, Any],
                    model: str = MODEL_DECISIONS,
                    verdicts_at: Optional[VerdictsAt] = None) -> PeriodResult:
    """All ``days`` (oldest first) as one chained run."""
    chain = PeriodChain(params, cfg, model, verdicts_at)
    out = [chain.add(d) for d in sorted(days, key=lambda d: d.date)]
    chain.finish()
    return PeriodResult(days=out,
                        stored_energy_value=round(chain.stored_energy_value, 4),
                        stored_energy_kwh=round(chain.stored_energy_kwh, 4),
                        stretches=chain.stretches)
