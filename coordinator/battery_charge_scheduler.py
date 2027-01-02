"""Battery charge scheduler — decides when and how much to charge from grid.

The scheduler runs a rolling-horizon evaluation: the nightly
planning window opens at the trigger time (default 21:00) and the plan
is re-evaluated every ``replan_interval_min`` minutes until the window
closes (default 9 h later, 06:00). Each evaluation:
1. Calculates energy deficit: expected consumption - corrected solar forecast
2. Converts deficit to target SOC
3. Performs break-even check: only charge if night rate/efficiency +
   degradation cost < daytime rate (both derived from the actual
   day-ahead price series when a dynamic tariff is configured)
4. Selects the cheapest contiguous price window (dynamic tariff) or
   uses the full NT window (static)
5. Publishes SchedulerDecision — the battery pipeline actuates it (#624)
6. Monitors SOC and stops when target reached

Re-plans immediately on day-ahead price updates, SOC drift and EV
plug events. Coordinates with EV night charging via shared peak limit.
"""
from __future__ import annotations

import logging
import math
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import Enum
from typing import Callable, List, Optional, Tuple, Any, TYPE_CHECKING
from collections.abc import Sequence

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from ..consts.core import BATTERY_SOC_STEP_CONFIRM_READS
from .home_battery_size import saved_home_size
from ..tariff.value_layer import export_not_worth

if TYPE_CHECKING:
    from ..tariff.tariff_provider import TariffProvider


_LOGGER = logging.getLogger(__name__)

#: (#1566) The break-even prices a charge at the cheapest price step ahead:
#: one quarter hour (an hourly price list answers with its hour). The plan
#: opens each hour priced under ``max_charge_price``, the same break-even
#: asked per hour (class 209), so the verdict asks it of the best hour. The
#: mean of the cheapest 4 hours refused hours the plan books, and a re-plan
#: during the charge lost the hours already used: at 04:00 the 03:00 hour
#: left the mean, and the charge stopped at 57 %.
BREAK_EVEN_STEP_H = 0.25
#: (#1566) The shortest window the break-even asks: the slot in progress.
BREAK_EVEN_NOW_H = 1 / 60


class SchedulerState(Enum):
    """State of the battery charge scheduler."""

    IDLE = "idle"
    EVALUATING = "evaluating"
    SCHEDULED = "scheduled"
    WAITING_FOR_SLOT = "waiting_for_slot"
    CHARGING = "charging"
    TARGET_REACHED = "target_reached"
    NOT_NEEDED = "not_needed"
    NOT_PROFITABLE = "not_profitable"
    FAILED = "failed"
    DISCHARGING_ARBITRAGE = "discharging_arbitrage"
    """#523 — the scheduler decided to SELL stored energy to the grid
    this cycle (export price beats the recharge cost). The mirror of
    SCHEDULED: same price economics, opposite direction."""


@dataclass
class SchedulerDecision:
    """Result of the daily charge evaluation."""

    state: SchedulerState
    target_soc: float = 0.0
    deficit_kwh: float = 0.0
    hours_needed: int = 0
    discharge_power_w: float = 0.0
    """Used iff state == DISCHARGING_ARBITRAGE (#523) — battery→grid power."""
    floor_soc: float = 0.0
    """Used iff state == DISCHARGING_ARBITRAGE (#523) — reserve floor."""
    charge_power_w: float = 0.0
    """Used iff state == SCHEDULED — grid→battery charge power. decide_battery
    reads this to actuate FORCE_CHARGE; without it the scheduled charge would
    issue 0 W (B1). Populated from ``SchedulerConfig.battery_max_charge_power_w``."""
    duration_min: int = 60
    """Used iff state == SCHEDULED — force-charge safety timeout (minutes)."""
    from_arbitrage: bool = False
    """True for every verdict produced by ``evaluate_arbitrage`` (#533),
    firing or not. Lets ``decide_battery`` route the STOP correctly: an
    arbitrage non-firing verdict (not_profitable / not_needed-at-reserve) must
    STOP_FORCE_DISCHARGE, whereas the night scheduler's same-named states stop
    a force-CHARGE. Without this the stop relied on a Huawei-only coincidence
    (its stop-charge service also clears a forcible discharge)."""
    from_forecast_spend: bool = False
    """(#778) True on verdicts from ``evaluate_forecast_sell`` — the
    forecast-led spend trigger. decide_battery then checks the SPEND plan
    gate (``view.forecast_sell``) and the SPEND master switch
    (``forecast_spending_enabled``) instead of arbitrage's; everything
    else (floors, budget cap, permissions, fleet split) is shared."""
    price_forced: bool = False
    """(#638 one-gate C4) True only on the negative-price override —
    being PAID to consume is a reactive price gate, so decide_battery
    bypasses the plan gate for it. Every other SCHEDULED verdict
    force-charges only inside the joint plan's battery block."""
    max_charge_price: Optional[float] = None
    """(#1362) Used iff state == SCHEDULED (not ``price_forced``): the import
    price a grid kWh must stay below to pay — the break-even above, asked
    per hour: ``(peak_rate - wear) x roundtrip_efficiency``. The plan books
    the charge in no grid hour at or above it. The break-even passed on the
    cheapest hours; a deficit those hours could not hold went to the peak
    hours, and a G12w home charged at 21:30 at the peak price. None = no
    limit (a negative price, or a verdict saved before this field)."""
    day_deadline: Optional[datetime] = None
    """(#1362) Set only on a verdict planned in the DAY window (the switch
    ``battery_day_cheap_charge``): the end of the cheap day hours the charge
    is for. The plan books it before this time; the night-end reset keeps
    it. None = a night verdict, exactly as before."""
    reason: str = ""
    evaluated_at: Optional[datetime] = None

    @property
    def should_charge(self) -> bool:
        """Whether the scheduler decided to charge."""
        return self.state in (SchedulerState.SCHEDULED, SchedulerState.WAITING_FOR_SLOT, SchedulerState.CHARGING)


def _num(value: Any, default: float) -> float:
    """A config number, or its documented default when the key holds null.

    ``None`` is an absence, not a zero: ``dict.get(key, default)`` hands the
    default back only when the key is MISSING, and an options file that
    carries ``"battery_arbitrage_reserve_soc": null`` is how one install
    reached the scheduler with ``None`` (#932). An explicit 0 is a choice
    and is honoured.
    """
    if value is None:
        return float(default)
    try:
        return float(value)
    except (TypeError, ValueError):
        return float(default)


#: (arch audit) How old a forecast may be before SEM stops using it.
STALE_FORECAST_HOURS_DEFAULT = 6


def stale_forecast_hours(config: dict[str, Any]) -> float:
    """(arch audit) THE read of ``battery_stale_forecast_hours``: the
    scheduler's own staleness setting, also the age limit of the last good
    forecast in ``available_forecast()`` — past it every reader sees none."""
    raw = (config or {}).get("battery_stale_forecast_hours")
    try:
        return float(raw) if raw not in (None, "") and float(raw) > 0 \
            else STALE_FORECAST_HOURS_DEFAULT
    except (TypeError, ValueError):
        return STALE_FORECAST_HOURS_DEFAULT


def _half_cycle_cost(config: dict[str, Any]) -> float:
    """(arch audit) THE read of the battery wear setting (per half cycle).
    ``battery_cycle_cost`` is the one name. (#1528) A value saved under the
    old per-kWh name is moved to it, halved, by the 18.3 entry migration."""
    raw = config.get("battery_cycle_cost")
    if raw is None or raw == "":
        return 0.0
    try:
        return max(0.0, float(raw))
    except (TypeError, ValueError):
        return 0.0


@dataclass
class SchedulerConfig:
    """Configuration for the battery charge scheduler."""

    # Feature toggle
    enabled: bool = False  # Off by default — user must opt in

    # Battery parameters
    battery_capacity_kwh: float = 10.0
    battery_usable_capacity_kwh: float = 9.5  # Accounting for min SOC
    # (#1306) True only when the user set the usable share themselves; setup
    # never writes it, so an unset one follows the nameplate at 95 %.
    usable_capacity_explicit: bool = False
    battery_min_soc: float = 5.0  # Don't plan below this
    battery_max_charge_power_w: float = 5000.0
    roundtrip_efficiency: float = 0.92  # Round-trip (charge + discharge losses)

    # Degradation cost: battery_price / (capacity * 2 * rated_cycles)
    # Example LUNA2000 10kWh, 6000 cycles, 8000 EUR → 0.067 EUR/kWh
    # Runtime fallback is 0.0 (check disabled) so upgrading installs
    # that never set the key keep their pre-v1.7.3 break-even behavior
    # (#485 F5 — a silent 0.02 default flipped thin-margin nights to
    # NOT_PROFITABLE). New configs get 0.02 suggested in the form
    # (config_flow), where the value is visible before it applies.
    battery_cycle_cost: float = 0.0  # Cost per kWh throughput (half-cycle)

    @property
    def wear_per_kwh(self) -> float:
        """(arch audit) THE wear cost of one stored kWh: a charge and a
        discharge, two half cycles. The break-evens and the arbitrage advice
        all read it here."""
        return float(self.battery_cycle_cost or 0.0) * 2

    # Scheduling parameters
    trigger_hour: int = 21  # Hour the nightly planning window opens (0-23)
    trigger_minute: int = 0
    min_deficit_kwh: float = 2.0  # Don't bother charging less than this
    forecast_confidence: float = 0.8  # Safety margin on forecast (use 80%)
    max_target_soc: float = 95.0  # Never plan above this

    # Rolling horizon: instead of a single 21:00 decision the
    # scheduler re-evaluates every ``replan_interval_min`` minutes for
    # ``planning_window_hours`` after the trigger time (21:00 → 06:00 by
    # default), picking up price updates, forecast refreshes and SOC
    # drift the way receding-horizon (MPC-style) schedulers do.
    replan_interval_min: int = 30
    planning_window_hours: int = 9
    # (#1362) Also plan a grid charge in the cheap DAY hours (a G12w
    # 13:00-15:00 window) — the rest of the day, from the night window's end
    # to its trigger. Off by default: the day stays closed, as before.
    day_charge_enabled: bool = False

    # Block-wise cheapest-window selection (#247): charge in one
    # contiguous block instead of scattered cheapest slots — avoids
    # start/stop cycling on the inverter at slightly higher cost.
    prefer_consecutive_window: bool = True

    # Forecast fallback
    forecast_fallback_soc: float = 70.0  # Target SOC when forecast unavailable
    pessimism_weight: float = 0.3  # 0.0 = trust forecast, 1.0 = full pessimistic

    # Re-plan triggers
    replan_soc_deviation_pct: float = 5.0  # Re-evaluate if SOC deviates this much
    replan_on_ev_change: bool = True  # Re-evaluate when EV connects/disconnects

    # (#1069) No peak fields. ``peak_limit_w`` and ``max_grid_import_w``
    # were written here and read by nothing, so a reader saw a "peak-aware"
    # planner that was not. The grid limit is read LIVE, once per cycle:
    # the joint plan sizes blocks against ``_planning_peak_w`` and
    # ``decide_battery`` caps every forced charge to the slot's room.
    # #604: internal planner knob — the legacy ``ev_priority_over_battery``
    # config key no longer feeds it (it was never reachable from any UI, so
    # this always held its default True; the v14→v15 migration deletes the
    # key). The list-based replacement is the unified device-priority list
    # (#576): the battery's list position vs the charger's, once the
    # battery's position is plumbed into this planner.
    ev_priority: bool = True  # EV gets priority over battery in peak conflicts

    # Negative tariff handling
    force_charge_on_negative_price: bool = True  # Always charge during negative prices

    # #523 — export arbitrage (battery → grid). The mirror of charge-on-
    # cheap: sell stored energy when the dynamic export price beats the
    # cost of recharging it later (reusing roundtrip_efficiency +
    # battery_cycle_cost). Opt-in; never sells below the reserve floor.
    arbitrage_enabled: bool = False
    arbitrage_min_export_price: float = 0.20  # /kWh floor worth cycling for
    arbitrage_reserve_soc: float = 50.0       # never sell below this SOC
    max_discharge_power_w: float = 5000.0     # battery→grid power when selling
    arbitrage_max_export_w: float = 0.0       # #533: cap the sell power so
    # arbitrage can't create a billed grid peak (capacity-tariff markets). 0 =
    # no cap. Defaults to the configured grid export limit (max_export_power).

    @classmethod
    def from_config(cls, config: dict[str, Any]) -> "SchedulerConfig":
        """Create from HA config entry options."""
        return cls(
            enabled=config.get("battery_charge_scheduler_enabled", False),
            # (#1528) 10 is a placeholder, not the default a home gets: each
            # cycle the coordinator hands in the size it uses (saved, else
            # detected, else 15) through ``set_fleet_capacity_kwh``. The 10
            # stays in force only while SEM sees no battery.
            battery_capacity_kwh=saved_home_size(config, 10.0),
            battery_usable_capacity_kwh=(
                float(config["battery_usable_capacity_kwh"])
                if config.get("battery_usable_capacity_kwh")
                else float(saved_home_size(config) or 10.0) * 0.95),
            usable_capacity_explicit=bool(config.get("battery_usable_capacity_kwh")),
            battery_min_soc=config.get("battery_min_soc", 5.0),
            battery_max_charge_power_w=config.get("battery_max_charge_power_w", 5000.0),
            roundtrip_efficiency=config.get("battery_roundtrip_efficiency", 0.92),
            battery_cycle_cost=_half_cycle_cost(config),
            # int(float()) coercion is load-bearing (#493): the
            # options-flow NumberSelector stores floats (21.0) and
            # datetime.replace(hour=21.0) raises TypeError — killing the
            # scheduler evaluation on every cycle for any user who ever
            # saved the battery-scheduler options page. The float() hop
            # also survives string-shaped storage ("21.0"), which a bare
            # int() would re-crash on with ValueError.
            trigger_hour=int(float(config.get("battery_precharge_trigger_hour", 21))),
            trigger_minute=int(float(config.get("battery_precharge_trigger_minute", 0))),
            replan_interval_min=max(5, int(config.get("battery_replan_interval_min", 30))),
            planning_window_hours=max(1, min(24, int(config.get("battery_planning_window_hours", 9)))),
            day_charge_enabled=bool(config.get("battery_day_cheap_charge", False)),
            prefer_consecutive_window=config.get("battery_prefer_consecutive_window", True),
            min_deficit_kwh=config.get("battery_min_deficit_kwh", 2.0),
            forecast_confidence=config.get("battery_forecast_confidence", 0.8),
            max_target_soc=config.get("battery_max_target_soc", 95.0),
            forecast_fallback_soc=config.get("battery_forecast_fallback_soc", 70.0),
            pessimism_weight=config.get("battery_pessimism_weight", 0.3),
            replan_soc_deviation_pct=config.get("battery_replan_soc_deviation", 5.0),
            replan_on_ev_change=config.get("battery_replan_on_ev_change", True),
            force_charge_on_negative_price=config.get("battery_force_charge_negative_price", True),
            arbitrage_enabled=config.get("battery_grid_arbitrage_enabled", False),
            # (#932 audit / the spendable_budget lesson) ``config.get(key,
            # default)`` returns None when the key EXISTS holding null — how
            # a hand-edited or migrated options file looks — and None then
            # reached ``current_soc <= cfg.arbitrage_reserve_soc`` as a
            # TypeError, swallowed by the cycle's blanket except: arbitrage
            # silently off, no Repair. An explicit 0 stays a choice; None is
            # an absence and takes the documented default.
            arbitrage_min_export_price=_num(config.get("battery_arbitrage_min_export_price"), 0.20),
            arbitrage_reserve_soc=_num(config.get("battery_arbitrage_reserve_soc"), 50.0),
            max_discharge_power_w=_num(config.get("battery_max_discharge_power"), 5000.0),
            # #533: cap the arbitrage sell power. Explicit key wins; else fall
            # back to the grid export limit (max_export_power); 0 = uncapped.
            arbitrage_max_export_w=float(
                config.get("battery_arbitrage_max_export_w",
                           config.get("max_export_power", 0.0)) or 0.0
            ),
        )


class BatteryChargeScheduler:
    """Daily battery charge scheduler using forecast + tariff optimization.

    Lifecycle:
    - Created once when coordinator initializes
    - `evaluate()` called at trigger time (21:00) to make the daily
      charge decision; `evaluate_arbitrage()` mirrors it for discharge
    - The verdict is actuated through ``decide_battery`` /
      ``actuate_battery`` every coordinator cycle (~10s)
    - `reset()` called when night ends or manually
    """

    def __init__(
        self,
        hass: HomeAssistant,
        scheduler_config: SchedulerConfig,
    ) -> None:
        # (#624) The scheduler is a pure planner: it produces
        # SchedulerDecision; actuation belongs to the battery pipeline
        # (decide_battery -> actuate_battery -> BatteryControlAdapter).
        # The old standalone BatteryChargeAdapter dependency was
        # vestigial (its is_active was always False here).
        self.hass = hass
        self._config = scheduler_config
        self._decision: SchedulerDecision = SchedulerDecision(state=SchedulerState.IDLE)
        self._last_evaluation_date: Optional[datetime] = None
        self._charge_started_at: Optional[datetime] = None
        self._planned_soc: Optional[float] = None  # For re-plan deviation check
        self._last_ev_connected: Optional[bool] = None  # For re-plan on EV change
        self._price_fingerprint: Optional[int] = None  # For re-plan on price updates
        # Rolling-horizon anchor (#485 F1): the SOC at the FIRST
        # evaluation of the night's planning window. Re-evaluations
        # compute the charge target from this anchor, not from the
        # live SOC — otherwise every replan re-adds the full deficit
        # on top of the energy already grid-charged tonight and the
        # target ratchets toward max_target_soc.
        self._window_anchor_soc: Optional[float] = None
        self._window_anchor_at: Optional[datetime] = None
        # (#1575, class 159) The window's grid charge is a job: open from
        # the first SCHEDULED verdict of the window until the pack is seen
        # at its target (``note_level``). While it is open it goes on to
        # its target, between blocks too; after it, no new charge smaller
        # than ``min_deficit_kwh`` starts. The key is the window it is for.
        self._job_window: Optional[datetime] = None
        self._job_day: bool = False
        self._job_target: float = 0.0
        self._job_done_reads: int = 0

    @property
    def enabled(self) -> bool:
        """Whether the scheduler feature is enabled."""
        return self._config.enabled

    @property
    def decision(self) -> SchedulerDecision:
        """Current scheduler decision."""
        return self._decision

    @property
    def state(self) -> SchedulerState:
        """Current scheduler state."""
        return self._decision.state

    @property
    def has_price_fingerprint(self) -> bool:
        """Whether a price fingerprint was captured at evaluation time.

        The coordinator skips computing the live series fingerprint
        when there is nothing to compare it against (#485 F2).
        """
        return self._price_fingerprint is not None

    def set_fleet_capacity_kwh(self, capacity_kwh: float) -> None:
        """(#1306) The fleet's nameplate for this cycle. An unset usable
        share follows it at 95 %: setup never wrote
        ``battery_usable_capacity_kwh``, so every install planned its night
        charge on 9.5 kWh whatever its battery size. A share the user set
        is kept as given."""
        cap = float(capacity_kwh or 0.0)
        if cap <= 0:
            return
        self._config.battery_capacity_kwh = cap
        if not self._config.usable_capacity_explicit:
            self._config.battery_usable_capacity_kwh = cap * 0.95

    def evaluate(
        self,
        current_soc: float,
        forecast_tomorrow_kwh: float,
        expected_consumption_kwh: float,
        off_peak_rate: Optional[float],
        peak_rate: Optional[float],
        tariff_provider: TariffProvider | None = None,
        correction_factor: float = 1.0,
        forecast_available: bool = True,
        current_price: float = 0.0,
        floor_soc: float = 0.0,
        bridge_slots: Optional[List[Tuple[Optional[float], float]]] = None,
        day_deadline: Optional[datetime] = None,
        bridge_rate: Optional[float] = None,
    ) -> SchedulerDecision:
        """Run the daily charge evaluation.

        Args:
            current_soc: Current battery SOC (0-100%)
            forecast_tomorrow_kwh: Raw solar forecast for the upcoming solar day
            expected_consumption_kwh: Expected daily consumption
            off_peak_rate: Effective night charge rate per kWh (None = unknown)
            peak_rate: Effective daytime rate per kWh (None = unknown)
            tariff_provider: Optional DynamicTariffProvider for cheapest-hour scheduling
            correction_factor: Forecast correction factor from ForecastTracker
            forecast_available: Whether a solar forecast is available
            current_price: Current electricity price (for negative tariff detection)
            floor_soc: The floor the plan reports (reserve / end of discharge)
            bridge_slots: (price, kWh) per hour from the window's end until
                solar covers the load; the hours dearer than a charge are
                what the battery must carry (#1377). A negative kWh is sun
                surplus that fills the pack for free (#1362 day window).
            day_deadline: (#1362) a DAY-window plan: the end of the cheap day
                hours this charge must land in. The pack is charged from where
                it is (no night anchor) and the verdict carries the deadline.
            bridge_rate: (#1566) what a kWh for the bridge hours is bought
                at; None = ``off_peak_rate``. The night passes the mean of
                its cheapest 4 h here, while ``off_peak_rate`` is its single
                cheapest step: one cheap hour does not hold the whole bridge.

        Returns:
            SchedulerDecision with the charge plan
        """
        now = dt_util.now()
        self._last_evaluation_date = now

        # Anchor the night's target on the SOC at the first evaluation
        # of this planning window (#485 F1). Later re-evaluations keep
        # the anchor: fresh prices/forecasts can still change the plan,
        # but charging progress must not inflate the target.
        window_start = self._window_start(now)
        if day_deadline is not None:
            # (#1362) The day has no night anchor: the dear morning drains
            # the pack before the cheap day hours, so the need is from where
            # it is. The target does not move with the charge (the bridge
            # need already subtracts the level it starts from).
            anchor_soc = current_soc
        else:
            if (self._window_anchor_at != window_start
                    or self._window_anchor_soc is None):
                self._window_anchor_soc = current_soc
                self._window_anchor_at = window_start
            anchor_soc = self._window_anchor_soc
        job_key = self._job_key(now, day_deadline is not None)
        job_open = self._job_window == job_key

        # Capture the price-series fingerprint so should_replan() can
        # detect day-ahead price updates that arrive after this plan.
        self._price_fingerprint = None
        if tariff_provider is not None and hasattr(tariff_provider, "price_series_fingerprint"):
            try:
                self._price_fingerprint = tariff_provider.price_series_fingerprint()
            except (ValueError, TypeError, AttributeError):
                self._price_fingerprint = None

        # Feature toggle check
        if not self._config.enabled:
            self._decision = SchedulerDecision(
                state=SchedulerState.IDLE,
                reason="Battery charge scheduler is disabled",
                evaluated_at=now,
            )
            return self._decision

        # Negative tariff override — always charge during negative prices
        if (
            self._config.force_charge_on_negative_price
            and current_price < 0
            and current_soc < self._config.max_target_soc
        ):
            target_soc = self._config.max_target_soc
            actual_charge_kwh = (target_soc - current_soc) / 100 * self._config.battery_usable_capacity_kwh
            charge_power_kw = self._config.battery_max_charge_power_w / 1000
            hours_needed = max(1, int(actual_charge_kwh / charge_power_kw + 0.5))

            self._decision = SchedulerDecision(
                state=SchedulerState.SCHEDULED,
                target_soc=target_soc,
                deficit_kwh=actual_charge_kwh,
                hours_needed=hours_needed,
                charge_power_w=self._config.battery_max_charge_power_w,
                price_forced=True,
                # (#1362) the charge is for the hours that pay to take power:
                # a plan built from it, or from it restored after a restart
                # (``price_forced`` is not saved), books no other hour
                max_charge_price=0.0,
                reason=f"Negative price ({current_price:.3f}/kWh) — charging to {target_soc:.0f}%",
                evaluated_at=now,
            )
            self._planned_soc = current_soc
            # (#1575) Not the window's job: a paid charge is not the night's
            # need, and opening it would lift Min deficit for that need.
            return self._decision

        # Forecast fallback: 3-tier strategy
        if day_deadline is not None:
            # (#1362) A day plan carries its sun hour by hour in
            # bridge_slots and no day total, so the 0 kWh here is not a
            # missing forecast; warn only when there truly is none.
            effective_forecast = 0.0
            if not forecast_available:
                _LOGGER.warning(
                    "Battery scheduler: no forecast available, using "
                    "conservative fallback")
        else:
            effective_forecast = self._resolve_forecast(
                forecast_tomorrow_kwh,
                expected_consumption_kwh,
                correction_factor,
                forecast_available,
            )

        # Calculate energy deficit
        deficit_kwh = expected_consumption_kwh - effective_forecast
        _LOGGER.debug(
            "Battery scheduler evaluation: consumption=%.1f kWh, forecast=%.1f kWh "
            "(raw=%.1f, correction=%.2f, confidence=%.0f%%, available=%s), "
            "deficit=%.1f kWh",
            expected_consumption_kwh,
            effective_forecast,
            forecast_tomorrow_kwh,
            correction_factor,
            self._config.forecast_confidence * 100,
            forecast_available,
            deficit_kwh,
        )

        # (#1377) The battery must also carry the dear hours before solar
        # takes over, from the floor up. A full-day sum cannot see them:
        # tomorrow's sun may cover tomorrow's use and still leave 04:00-09:00
        # on the grid at the dear rate.
        bridge_kwh = self._bridge_kwh(
            bridge_slots,
            off_peak_rate if bridge_rate is None else _price_or_none(bridge_rate))
        bridge_driven = False
        if bridge_kwh > 0:
            usable = self._config.battery_usable_capacity_kwh
            need_kwh = (floor_soc + bridge_kwh / usable * 100 - anchor_soc) / 100 * usable
            if need_kwh > deficit_kwh:
                deficit_kwh = need_kwh
                bridge_driven = True

        # No deficit — solar covers consumption
        if deficit_kwh <= 0:
            self._job_window = None      # (#1575) nothing left to do
            self._decision = SchedulerDecision(
                state=SchedulerState.NOT_NEEDED,
                deficit_kwh=0.0,
                reason="Solar forecast covers expected consumption",
                evaluated_at=now,
            )
            return self._decision

        # Below minimum threshold. (#1575) Not while the window's charge is
        # open: the day plan counts its need from the live level, so the
        # need shrinks as the charge goes on, and this stopped every day
        # charge short of its target by up to the threshold. The target
        # below ends it.
        if deficit_kwh < self._config.min_deficit_kwh and not job_open:
            self._decision = SchedulerDecision(
                state=SchedulerState.NOT_NEEDED,
                deficit_kwh=deficit_kwh,
                reason=f"Deficit {deficit_kwh:.1f} kWh below threshold {self._config.min_deficit_kwh:.1f} kWh",
                evaluated_at=now,
            )
            return self._decision

        # Price data missing — can't verify break-even, don't grid-charge
        # blind. The coordinator falls back to static config rates before
        # calling us, so this only fires when no rate is known at all
        # (previously a None rate crashed the division below).
        # (#1362) a rate that is no finite number is no rate: a NaN passed
        # the break-even below (every NaN compare is False)
        off_peak_rate = _price_or_none(off_peak_rate)
        peak_rate = _price_or_none(peak_rate)
        if off_peak_rate is None or peak_rate is None:
            self._decision = SchedulerDecision(
                state=SchedulerState.NOT_PROFITABLE,
                deficit_kwh=deficit_kwh,
                reason="Price data unavailable — cannot verify break-even, skipping grid charge",
                evaluated_at=now,
            )
            return self._decision

        # Break-even check: is grid charging profitable?
        # Include battery degradation cost: charge must save more than it wears
        effective_charge_cost = off_peak_rate / self._config.roundtrip_efficiency
        cycle_cost = self._config.wear_per_kwh  # Full cycle = 2x half-cycle
        total_charge_cost = effective_charge_cost + cycle_cost

        if total_charge_cost >= peak_rate:
            self._decision = SchedulerDecision(
                state=SchedulerState.NOT_PROFITABLE,
                deficit_kwh=deficit_kwh,
                reason=(
                    f"Not profitable: charge cost {total_charge_cost:.3f}/kWh "
                    f"(off-peak {effective_charge_cost:.3f} + degradation {cycle_cost:.3f}) "
                    f">= peak rate {peak_rate:.3f}/kWh"
                ),
                evaluated_at=now,
            )
            return self._decision

        # Calculate target SOC from the window anchor, NOT the live SOC
        # (#485 F1): re-evaluations during an active charge would
        # otherwise stack the deficit on top of the charging progress.
        soc_increase_needed = (deficit_kwh / self._config.battery_usable_capacity_kwh) * 100
        target_soc = min(
            self._config.max_target_soc,
            anchor_soc + soc_increase_needed,
        )
        # (#1377) A plan that charges never ends below the floor it reports.
        if target_soc < floor_soc:
            target_soc = min(self._config.max_target_soc, floor_soc)
            deficit_kwh = max(
                deficit_kwh,
                (target_soc - anchor_soc) / 100 * self._config.battery_usable_capacity_kwh,
            )

        # Already at or above target
        if current_soc >= target_soc - 1.0:  # 1% tolerance
            self._job_window = None      # (#1575) the job is done
            self._decision = SchedulerDecision(
                state=SchedulerState.NOT_NEEDED,
                target_soc=target_soc,
                deficit_kwh=deficit_kwh,
                # (#983) The gate carries a 1 % tolerance the sentence did
                # not: at 79 % against an 80 % target it printed "79% >= 80%",
                # false in its own operands. State the reading and the target,
                # and the slack that made them equal.
                reason=(f"Already at target SOC ({current_soc:.0f}% of "
                        f"{target_soc:.0f}%, within the 1% tolerance)"),
                evaluated_at=now,
            )
            return self._decision

        # Calculate hours needed for charging. Keep the fractional value
        # for the cheapest-window request (a 1.2 h charge should not book
        # 2 h of slots); the rounded-up integer is for display + the
        # adapter's safety duration.
        actual_charge_kwh = (target_soc - current_soc) / 100 * self._config.battery_usable_capacity_kwh

        # (#1575) The threshold is for the charge SEM would start NOW. The
        # night's need above is counted from the window's first level, so
        # after the charge filled the pack it still read 13.6 kWh, and each
        # re-plan started a 0.3 kWh top-up once the house took 1 %. The
        # window's open charge goes on to its target.
        if (actual_charge_kwh < self._config.min_deficit_kwh
                and not job_open):
            self._decision = SchedulerDecision(
                state=SchedulerState.NOT_NEEDED,
                target_soc=target_soc,
                deficit_kwh=deficit_kwh,
                # CAUSE: the branch tests `actual_charge_kwh` (the target
                # less the live level) under the threshold, no job open.
                reason=(f"Charge {actual_charge_kwh:.1f} kWh "
                        f"({current_soc:.0f}% → {target_soc:.0f}%) below "
                        f"threshold {self._config.min_deficit_kwh:.1f} kWh"),
                evaluated_at=now,
            )
            return self._decision
        charge_power_kw = self._config.battery_max_charge_power_w / 1000
        hours_needed_f = actual_charge_kwh / charge_power_kw
        hours_needed = max(1, int(-(-hours_needed_f // 1)))  # ceil
        self._planned_soc = current_soc
        self._open_job(job_key, day_deadline is not None, target_soc)

        # (#638 one-gate C4) The window pick is GONE — this used to call
        # find_cheapest_hours + _plan_night_schedule here, the second
        # selector beside the joint planner. A SCHEDULED verdict now means
        # exactly: "economics cleared; pre-charge deficit_kwh to target_soc
        # at charge_power_w — whenever the plan's battery block says".
        self._decision = SchedulerDecision(
            state=SchedulerState.SCHEDULED,
            target_soc=target_soc,
            deficit_kwh=deficit_kwh,
            hours_needed=hours_needed,
            charge_power_w=self._config.battery_max_charge_power_w,
            max_charge_price=self._max_charge_price(peak_rate),
            day_deadline=day_deadline,
            reason=(
                f"Charge {actual_charge_kwh:.1f} kWh "
                f"({current_soc:.0f}% → {target_soc:.0f}%) "
                f"in {hours_needed}h"
                + (f" (dear hours before solar need {bridge_kwh:.1f} kWh)"
                   if bridge_driven else "")
            ),
            evaluated_at=now,
        )
        _LOGGER.info(
            "Battery charge scheduled: %s (window: the joint plan's battery block)",
            self._decision.reason,
        )
        return self._decision

    def _max_charge_price(self, peak_rate: float) -> float:
        """(#1362) The break-even of ``evaluate`` solved for the charge
        price: ``p / efficiency + wear < peak_rate`` holds exactly when
        ``p < (peak_rate - wear) x efficiency``. A grid hour at or above
        this price loses money on every kWh it stores."""
        wear = self._config.wear_per_kwh
        return float((peak_rate - wear) * self._config.roundtrip_efficiency)

    def _bridge_kwh(self, slots: list[tuple[float | None, float]] | None, off_peak_rate: Optional[float]) -> float:
        """(#1377) kWh of the hours a charge beats: the ones priced above
        what a stored kWh costs. Unknown price = not counted, so a missing
        price never buys energy."""
        if not slots or off_peak_rate is None:
            return 0.0
        cost = self.charge_cost(off_peak_rate)
        dear = sum(k for p, k in slots if k > 0 and p is not None and p > cost)
        # (#1362) a negative row is sun surplus: it fills the pack for free.
        # The night bridge stops at the sun and never has one.
        free = -sum(k for _, k in slots if k < 0)
        return max(0.0, dear - free)

    def charge_cost(self, off_peak_rate: float) -> float:
        """What one stored kWh costs at ``off_peak_rate``: the round trip
        and the wear. An hour priced above it is one a charge beats."""
        return (off_peak_rate / self._config.roundtrip_efficiency
                + self._config.wear_per_kwh)

    def evaluate_arbitrage(
        self,
        current_soc: float,
        export_rate: float,
        import_forecast_min: Optional[float],
        enabled_override: Optional[bool] = None,
        export_threshold: Optional[float] = None,
    ) -> SchedulerDecision:
        """Per-cycle export-arbitrage check (#523) — the discharge mirror
        of ``evaluate()``'s charge planning, using the SAME economic model
        (``roundtrip_efficiency`` + ``battery_cycle_cost``).

        Sell stored energy to the grid when the dynamic export price beats
        the cost of recharging it later. Returns a DISCHARGING_ARBITRAGE
        decision when worthwhile, else a non-firing state.

        Stateless and cheap — the coordinator calls it every cycle (unlike
        ``evaluate()``, which plans the night at the trigger). It never
        runs while a charge is planned/active; the coordinator gates that.
        """
        now = dt_util.now()
        cfg = self._config

        # Every verdict from this method carries from_arbitrage=True (#533) so
        # decide_battery routes a non-firing stop to STOP_FORCE_DISCHARGE (not
        # the night scheduler's STOP_FORCE_CHARGE).
        def _v(**kw: Any) -> SchedulerDecision:
            return SchedulerDecision(from_arbitrage=True, evaluated_at=now, **kw)

        # ``enabled_override`` lets the coordinator run the economic check
        # even when the GLOBAL toggle is off — needed for per-battery
        # ``allow_arbitrage`` mode (#523). decide_battery then gates WHICH
        # battery acts on the verdict, so producing it here is safe.
        enabled = cfg.arbitrage_enabled if enabled_override is None else enabled_override
        if not enabled:
            return _v(state=SchedulerState.IDLE, reason="export arbitrage disabled")
        # Reserve floor — never sell the backup reserve.
        if current_soc <= cfg.arbitrage_reserve_soc:
            return _v(
                state=SchedulerState.NOT_NEEDED,
                reason=(
                    f"SOC {current_soc:.0f}% at/below reserve "
                    f"{cfg.arbitrage_reserve_soc:.0f}%"
                ),
            )
        # (#1090) A sale is an export: below the threshold it is not worth
        # sending, whatever the spread. The one rule, not a compare here.
        # None = the value rules are off (``value_rules_active``): the floor
        # below alone decides, exactly as before.
        if (export_threshold is not None
                and export_not_worth(export_rate, export_threshold)):
            # CAUSE: export_rate < export_threshold, tested on the line above
            return _v(
                state=SchedulerState.NOT_PROFITABLE,
                reason=(
                    f"export value {export_rate:.3f} below "
                    f"{export_threshold:g}/kWh — not worth exporting"
                ),
            )
        # Export must clear the configured floor to bother cycling.
        if export_rate < cfg.arbitrage_min_export_price:
            return _v(
                state=SchedulerState.NOT_PROFITABLE,
                reason=(
                    f"export {export_rate:.3f} < floor "
                    f"{cfg.arbitrage_min_export_price:.3f}/kWh"
                ),
            )
        # Profitability — the symmetric break-even to charge-on-cheap:
        # selling now must beat buying back later (cheapest upcoming import
        # ÷ round-trip efficiency) plus the battery degradation cost.
        #
        # #523: with NO import forecast we can't prove selling beats buying
        # back, so don't fire — without this the check was skipped and
        # arbitrage sold on the export floor alone (too eager; e.g. NL export
        # spot−margin is well below import all-in). Conservative default.
        if import_forecast_min is None:
            return _v(
                state=SchedulerState.NOT_PROFITABLE,
                reason="no import-price forecast — can't prove profitable, holding",
            )
        recharge_cost = (
            float(import_forecast_min) / cfg.roundtrip_efficiency
            + cfg.wear_per_kwh
        )
        if export_rate <= recharge_cost:
            return _v(
                state=SchedulerState.NOT_PROFITABLE,
                reason=(
                    f"export {export_rate:.3f} ≤ recharge break-even "
                    f"{recharge_cost:.3f}/kWh"
                ),
            )
        # #533: cap the sell power so arbitrage can't create a billed grid peak
        # (capacity-tariff markets). 0 = uncapped.
        sell_w = cfg.max_discharge_power_w
        if cfg.arbitrage_max_export_w > 0:
            sell_w = min(sell_w, cfg.arbitrage_max_export_w)
        return _v(
            state=SchedulerState.DISCHARGING_ARBITRAGE,
            discharge_power_w=sell_w,
            floor_soc=cfg.arbitrage_reserve_soc,
            reason=(
                f"export arbitrage: {export_rate:.3f}/kWh ≥ floor "
                f"{cfg.arbitrage_min_export_price:.3f}, SOC {current_soc:.0f}% > "
                f"reserve {cfg.arbitrage_reserve_soc:.0f}% → sell "
                f"{sell_w:.0f} W to grid"
            ),
        )

    def _resolve_forecast(
        self,
        forecast_tomorrow_kwh: float,
        expected_consumption_kwh: float,
        correction_factor: float,
        forecast_available: bool,
    ) -> float:
        """Forecast fallback strategy.

        Fresh forecast available — apply correction + confidence + pessimism.
        No forecast — charge conservatively to fallback SOC. (arch audit) A
        stale forecast is no forecast: ``available_forecast()`` drops it past
        ``stale_forecast_hours``, so no "stale but used" step remains.
        """
        conf = self._config

        if not forecast_available or forecast_tomorrow_kwh <= 0:
            # Tier 3: No forecast at all — return 0 so deficit = full consumption
            # The fallback SOC is handled by the evaluate caller or by planning
            # a conservative target
            _LOGGER.warning(
                "Battery scheduler: no forecast available, using conservative fallback"
            )
            return 0.0

        # Tier 1: Fresh forecast — apply standard correction + pessimism blend
        # pessimism_weight 0.3 means: 70% forecast + 30% pessimistic (lower) estimate
        optimistic = forecast_tomorrow_kwh * correction_factor * conf.forecast_confidence
        pessimistic = forecast_tomorrow_kwh * correction_factor * conf.forecast_confidence * 0.5
        effective = optimistic * (1.0 - conf.pessimism_weight) + pessimistic * conf.pessimism_weight

        return effective

    def should_replan(
        self,
        current_soc: float,
        ev_connected: bool,
        price_fingerprint: Optional[int] = None,
    ) -> bool:
        """Check if conditions changed enough to warrant re-evaluation.

        Triggers:
        1. Price series changed since the plan was made — new
           day-ahead prices can invalidate the chosen window AND flip a
           NOT_PROFITABLE / NOT_NEEDED verdict, so this fires for any
           completed evaluation, not only active charge plans.
        2. SOC deviated significantly from when plan was made
        3. EV connected/disconnected since last evaluation
        """
        # A re-plan is already pending (the coordinator clears
        # _last_evaluation_date to arm one) or no evaluation has run
        # yet — nothing new to detect. Without this, a price update
        # arriving outside the planning window re-fired the trigger
        # (and its INFO line) every coordinator cycle until the window
        # opened, ~2 lines per 10s for hours (#485 F2).
        if self._last_evaluation_date is None:
            return False

        if (
            price_fingerprint is not None
            and self._price_fingerprint is not None
            and price_fingerprint != self._price_fingerprint
            and self._decision.state not in (
                SchedulerState.IDLE,
                SchedulerState.TARGET_REACHED,
            )
        ):
            # Consume the change: one trigger per series update. The
            # next evaluate() re-captures the authoritative value.
            self._price_fingerprint = price_fingerprint
            _LOGGER.info(
                "Battery scheduler re-plan triggered: price series updated"
            )
            return True

        if not self._decision.should_charge:
            return False

        # SOC deviation check
        if self._planned_soc is not None:
            deviation = abs(current_soc - self._planned_soc)
            if deviation >= self._config.replan_soc_deviation_pct:
                _LOGGER.info(
                    "Battery scheduler re-plan triggered: SOC deviation %.1f%% "
                    "(was %.1f%%, now %.1f%%)",
                    deviation,
                    self._planned_soc,
                    current_soc,
                )
                return True

        # EV change check
        if self._config.replan_on_ev_change and self._last_ev_connected is not None:
            if ev_connected != self._last_ev_connected:
                _LOGGER.info(
                    "Battery scheduler re-plan triggered: EV %s",
                    "connected" if ev_connected else "disconnected",
                )
                self._last_ev_connected = ev_connected
                return True

        self._last_ev_connected = ev_connected
        return False

    def reset(self) -> None:
        """Reset scheduler to idle state (call when night ends)."""
        self._decision = SchedulerDecision(state=SchedulerState.IDLE)
        self._charge_started_at = None
        self._planned_soc = None
        self._last_ev_connected = None
        self._price_fingerprint = None
        self._window_anchor_soc = None
        self._window_anchor_at = None
        self._job_window = None
        self._job_day = False
        self._job_target = 0.0
        self._job_done_reads = 0

    def _job_key(self, now: datetime, day: bool) -> datetime:
        """(#1575) The window a charge planned at ``now`` belongs to."""
        return self._day_window_start(now) if day else self._window_start(now)

    def _period_key(self, now: datetime) -> datetime:
        """(#1575 r2) The window in force at ``now``: the night's while it
        runs, else the day's that follows it."""
        night = self._in_planning_window(now)
        return self._job_key(now, not night)

    def night_state(self, now: Optional[datetime] = None) -> dict[str, Any]:
        """(#1575 r2, class 222) What the plan of the window in force stands
        on, for the store: the level the night is counted from, the charge
        job, and the verdict in force now.

        All three lived in memory only. After a restart mid-night the next
        plan took the level the first charge had reached as the night's
        start and counted the whole need again (77 % → 99 % after a charge
        that had stopped at its target), and the plan's stash, written only
        when the plan is stamped, brought back a verdict whose charge had
        ended, which opened it again under Min deficit (93 % → 100 %)."""
        if now is None:
            now = dt_util.now()
        return {
            "key": self._period_key(now).isoformat(),
            "anchor_soc": self._window_anchor_soc,
            "anchor_at": (self._window_anchor_at.isoformat()
                          if self._window_anchor_at is not None else None),
            "job_window": (self._job_window.isoformat()
                           if self._job_window is not None else None),
            "job_day": bool(self._job_day),
            "job_target": float(self._job_target or 0.0),
            "verdict": serialize_battery_verdict(self._decision),
        }

    def diagnostics_snapshot(self, now: Optional[datetime] = None) -> dict[str, Any]:
        """(#1575) What the night plan knows, for the diagnostics download.

        Read only, JSON-safe: the verdict in force, the night it belongs to
        and the numbers the last evaluation counted from. Adds no state."""
        if now is None:
            now = dt_util.now()
        d = self._decision
        key = self._period_key(now)
        ev = d.evaluated_at
        return {
            "verdict": {
                "state": str(getattr(d.state, "value", "")) or None,
                "target_soc": float(d.target_soc),
                "planned_charge_kwh": float(d.deficit_kwh),
                "hours_needed": int(d.hours_needed),
                "charge_power_w": float(d.charge_power_w),
                "reason": d.reason or None,
                "made_at": ev.isoformat() if ev is not None else None,
                "price_forced": bool(d.price_forced),
            },
            "night": {
                "window": key.isoformat(),
                "anchor_soc": self._window_anchor_soc,
                "anchor_at": (self._window_anchor_at.isoformat()
                              if self._window_anchor_at is not None else None),
                "job_open": self._job_window == key,
                "job_target": float(self._job_target or 0.0),
                "job_day": bool(self._job_day),
            },
            "inputs": {
                "usable_capacity_kwh": float(
                    self._config.battery_usable_capacity_kwh),
                "level_at_last_plan": self._planned_soc,
                "deficit_kwh": float(d.deficit_kwh),
                "min_deficit_kwh": float(self._config.min_deficit_kwh),
                "max_target_soc": float(self._config.max_target_soc),
            },
            "last_evaluation": (self._last_evaluation_date.isoformat()
                                if self._last_evaluation_date is not None
                                else None),
        }

    def restore_night_state(self, payload: Any,
                            now: Optional[datetime] = None) -> bool:
        """(#1575 r2, class 222) Put back what ``night_state`` saved, at
        boot, after the plan's stash. Only a state saved in the window in
        force counts: one from another window says nothing of this one, and
        the stash's verdict stands as before. A state that counts is the
        truth for this window: its anchor, its job (open or not) and its
        verdict replace what the stash brought back. Anything malformed
        restores nothing (the #563 rule). True when it was applied."""
        if not isinstance(payload, dict):
            return False
        if now is None:
            now = dt_util.now()
        key = _local_time_or_none(payload.get("key"))
        if key is None or key != self._period_key(now):
            return False
        night = self._window_start(now)
        anchor_at = _local_time_or_none(payload.get("anchor_at"))
        anchor_soc = _level_or_none(payload.get("anchor_soc"))
        if anchor_at == night and anchor_soc is not None:
            self._window_anchor_soc = anchor_soc
            self._window_anchor_at = night
        else:
            self._window_anchor_soc = None
            self._window_anchor_at = None
        day = payload.get("job_day") is True
        job = _local_time_or_none(payload.get("job_window"))
        target = _level_or_none(payload.get("job_target"))
        if (job is not None and job == self._job_key(now, day)
                and target is not None and target > 0):
            self._job_window = self._job_key(now, day)
            self._job_day = day
            self._job_target = target
        else:
            self._job_window = None
            self._job_day = False
            self._job_target = 0.0
        self._job_done_reads = 0
        verdict = _verdict_from_payload(payload.get("verdict"))
        self._decision = verdict if verdict is not None else SchedulerDecision(
            state=SchedulerState.IDLE,
            # CAUSE: the state saved in this window holds no SCHEDULED
            # verdict — that is all this states.
            reason="restored: no grid charge stood before the restart")
        return True

    def _open_job(self, key: datetime, day: bool, target_soc: float) -> None:
        """(#1575) A SCHEDULED verdict: the window's charge is open, to the
        target the latest plan gives it."""
        if self._job_window != key:
            self._job_done_reads = 0
        self._job_window = key
        self._job_day = bool(day)
        self._job_target = float(target_soc)

    def note_level(self, current_soc: Any, now: Optional[datetime] = None) -> None:
        """(#1575, class 159) Every cycle, not only at a re-plan: the
        window's charge is done once the pack reads its target (the 1 %
        tolerance of ``evaluate``) ``BATTERY_SOC_STEP_CONFIRM_READS`` reads
        in a row, whatever the verdict says meanwhile. A re-plan sees the
        level every 30 minutes only, and the house can take 1 % in less:
        95 % reached at 00:45 read 93.8 % at 01:00. A level that is no
        number counts nothing. Done arms a re-plan: the SCHEDULED verdict
        and the plan's blocks booked for it must not run on."""
        if self._job_window is None:
            return
        if now is None:
            now = dt_util.now()
        if self._job_window != self._job_key(now, self._job_day):
            return
        try:
            soc = float(current_soc)
        except (TypeError, ValueError):
            return
        if soc != soc or self._job_target <= 0:
            return
        if soc < self._job_target - 1.0:
            self._job_done_reads = 0
            return
        self._job_done_reads += 1
        if self._job_done_reads < BATTERY_SOC_STEP_CONFIRM_READS:
            return
        self._job_window = None
        self._job_done_reads = 0
        self._last_evaluation_date = None
        _LOGGER.info(
            "Battery scheduler: the charge reached %.0f%% — planning again; "
            "no new charge under %.1f kWh this window (#1575)",
            self._job_target, self._config.min_deficit_kwh)

    def _window_start(self, now: datetime) -> datetime:
        """Start of the current (or most recent) planning window."""
        start = now.replace(
            hour=self._config.trigger_hour,
            minute=self._config.trigger_minute,
            second=0,
            microsecond=0,
        )
        if start > now:
            start -= timedelta(days=1)
        return start

    def _in_planning_window(self, now: datetime) -> bool:
        """Whether ``now`` falls inside the nightly planning window."""
        start = self._window_start(now)
        return start <= now < start + timedelta(hours=self._config.planning_window_hours)

    def in_day_window(self, now: Optional[datetime] = None) -> bool:
        """(#1362) The day part, with the day switch on: the rest of the day
        between the night window's end and its next trigger."""
        if not (self._config.enabled and self._config.day_charge_enabled):
            return False
        if now is None:
            now = dt_util.now()
        return not self._in_planning_window(now)

    def no_day_window(self, now: datetime,
                      switched_off: bool = False) -> SchedulerDecision:
        """(#1362) End the day verdict: no cheap day hours are left before
        tonight, or the day switch was turned off. NOT_NEEDED is a stop
        state, so a running day charge stops on the next cycle and the
        adapters put the user's settings back."""
        self._last_evaluation_date = now
        self._job_window = None          # (#1575) the day charge is over
        if switched_off:
            # CAUSE: the caller read the day switch (or the scheduler) off
            # while a day verdict stood — that is all this states.
            reason = "Day charge switched off"
        else:
            # CAUSE: the caller found no cheap run that ends before
            # tonight's trigger — that is all this states.
            reason = "No cheap day hours left before the night"
        self._decision = SchedulerDecision(
            state=SchedulerState.NOT_NEEDED,
            reason=reason,
            evaluated_at=now,
        )
        return self._decision

    def _day_window_start(self, now: datetime) -> datetime:
        """(#1362) Where the current day window opened: the end of the most
        recent night window."""
        return self._window_start(now) + timedelta(
            hours=self._config.planning_window_hours)

    def should_trigger_evaluation(self, now: Optional[datetime] = None) -> bool:
        """Check if it's time to run an evaluation.

        Rolling horizon: the first evaluation of the night runs
        when the planning window opens (trigger time, default 21:00);
        after that the scheduler re-evaluates every
        ``replan_interval_min`` minutes until the window closes
        (``planning_window_hours`` later, default 06:00) — picking up
        price updates, forecast refreshes and consumption surprises the
        way receding-horizon schedulers do. An externally requested
        re-plan (``_last_evaluation_date = None``, set by the
        coordinator when ``should_replan()`` fires) triggers on the
        next cycle inside the window — the legacy code armed it but
        only re-evaluated at the next day's trigger minute.
        """
        if not self._config.enabled:
            return False

        if now is None:
            now = dt_util.now()

        if self._in_planning_window(now):
            opened = self._window_start(now)
        elif self.in_day_window(now):
            opened = self._day_window_start(now)     # (#1362)
        else:
            return False

        # Re-plan requested (or first run after startup) inside the window
        if self._last_evaluation_date is None:
            return True

        # First evaluation of this window
        if self._last_evaluation_date < opened:
            return True

        # Rolling re-evaluation within the window
        elapsed_min = (now - self._last_evaluation_date).total_seconds() / 60
        return elapsed_min >= self._config.replan_interval_min


# ─────────────────────────────────────────────────────────────────
# (#638 one-gate C4c) — plan-derived entity view + verdict persistence
# ─────────────────────────────────────────────────────────────────

def bridge_slots(
    start: datetime,
    consumption_w: List[float],
    solar_w: List[float],
    price_at: Optional[Callable[[datetime], Optional[float]]],
    edges: Sequence[Any] = (),
    *,
    through_sun: bool = False,
    stop_price: Optional[float] = None,
) -> List[Tuple[Optional[float], float]]:
    """(#1377) (price, kWh) per hour from ``start`` until the sun covers the
    house. Empty when the sun profile is unknown: no profile, no bridge, so
    nothing is bought on a guess.

    (#1456) An hour with a price change inside it (``edges``, sorted, from
    ``day_ledger.tariff_edges``) gives one row per part, each with its share
    of the hour's kWh. Priced at the hour's start, a peak that begins at
    06:30 left half an hour of dear use out of the bridge."""
    from .day_ledger import next_slot_end
    out: List[Tuple[Optional[float], float]] = []
    if not consumption_w or not solar_w:
        return out
    for i, (cons, sun) in enumerate(zip(consumption_w, solar_w, strict=False)):
        if through_sun:
            # (#1362) The day bridge walks the dear hours after a cheap day
            # window up to the next cheap hour: a sun hour is not the end,
            # its surplus is a free kWh for the pack (a negative row).
            t0 = start + timedelta(hours=i)
            p0 = price_at(t0) if price_at else None
            if stop_price is not None and p0 is not None and p0 <= stop_price:
                break
            if sun > cons:
                out.append((p0, -(sun - cons) / 1000.0))
                continue
        elif sun > 0 and sun >= cons:
            break
        # only what the sun does not cover: in the hour it rises the battery
        # carries the gap, not the whole load (#1377 review)
        kwh = max(0.0, cons - max(0.0, sun)) / 1000.0
        t = start + timedelta(hours=i)
        hour_end = t + timedelta(hours=1)
        while t < hour_end:
            part_end = next_slot_end(t, hour_end, 3600, edges)
            share = (part_end - t).total_seconds() / 3600.0
            price = price_at(t) if price_at else None
            out.append((price, kwh * share))
            t = part_end
    return out


def next_cheap_window(
    now: datetime,
    price_at: Optional[Callable[[datetime], Optional[float]]],
    cost: float,
    *,
    open_before: datetime,
    step_min: int = 15,
) -> Optional[Tuple[datetime, datetime]]:
    """(#1362) The next run of cheap time (price at or below ``cost``, what a
    stored kWh costs) that starts before ``open_before`` (tonight's trigger):
    ``(start, end)``. ``start`` is ``now`` inside such a run. None = no such
    run before the night (a flat tariff, a window already gone, no prices)."""
    if price_at is None:
        return None
    step = timedelta(minutes=step_min)
    t = now.replace(second=0, microsecond=0)
    t -= timedelta(minutes=t.minute % step_min)

    def cheap(ts: datetime) -> bool:
        try:
            p = price_at(ts)
        except Exception:  # noqa: BLE001 — no price, no cheap hour
            return False
        return p is not None and p <= cost

    start = None
    while t < open_before:
        if cheap(t):
            start = max(t, now)
            break
        t += step
    if start is None:
        return None
    end = t + step
    limit = t + timedelta(hours=24)
    while end < limit and cheap(end):
        end += step
    return start, end


def cheapest_price_before(
    now: datetime,
    price_at: Optional[Callable[[datetime], Optional[float]]],
    open_before: datetime,
    step_min: int = 15,
) -> Optional[float]:
    """(#1362) The lowest import price from ``now`` up to ``open_before``
    (tonight's trigger): what the day charge would pay. None = no price
    known in that span. Asked of the day itself, so a cheaper night does
    not make the day's cheap hours look dear."""
    if price_at is None:
        return None
    best = None
    t = now.replace(second=0, microsecond=0)
    while t < open_before:
        try:
            p = price_at(t)
        except Exception:  # noqa: BLE001 — no price, no candidate
            p = None
        if isinstance(p, (int, float)) and not isinstance(p, bool) \
                and math.isfinite(p):
            best = p if best is None else min(best, p)
        t += timedelta(minutes=step_min)
    return best


def forecast_sun_w(
    start: datetime,
    hours: int,
    *,
    now: datetime,
    sunrise: datetime,
    sunset: datetime,
    left_today_kwh: float,
    tomorrow_kwh: float,
) -> List[float]:
    """(#1362) The weather forecast's sun, W per hour from ``start``: what is
    left of today spread over the rest of today's sine (the shape the day
    ledger uses), tomorrow's total over tomorrow's. The same hours the
    house draw list covers."""
    from .day_ledger import day_total_for_rest, expected_solar_kwh_between
    day = timedelta(days=1)
    # what the whole day must hold for ``left_today_kwh`` to be its rest
    today_kwh = day_total_for_rest(left_today_kwh, now,
                                   sunrise=sunrise, sunset=sunset)
    out: List[float] = []
    for i in range(max(0, hours)):
        t0 = start + timedelta(hours=i)
        t1 = t0 + timedelta(hours=1)
        kwh = 0.0
        for k, total in ((0, today_kwh), (1, tomorrow_kwh)):
            if total > 0:
                kwh += expected_solar_kwh_between(
                    max(t0, now), max(t1, now), day_kwh=total,
                    sunrise=sunrise + k * day, sunset=sunset + k * day)
        out.append(kwh * 1000.0)
    return out


def schedule_view_from_plan(plan: Any, now: datetime) -> dict[str, Any]:
    """The ``battery_scheduler_schedule`` entity payload, read from the
    stamped joint plan's ``battery`` blocks.

    Keeps the exact dict shape the deleted ``NightChargeSchedule.as_dict``
    published, so every dashboard consumer keeps working. ``ev_w`` is
    honestly 0 — the joint plan carries EV blocks under their own ids.
    Returns ``{}`` when there is no plan or no battery block: the entity
    reads "no schedule", same as a night the scheduler declined.
    """
    if not isinstance(plan, dict):
        return {}
    slots = []
    total_kwh = 0.0
    cost = 0.0
    for b in plan.get("blocks") or []:
        if b.get("id") != "battery":
            continue
        try:
            start = datetime.fromisoformat(str(b["start"]))
            end = datetime.fromisoformat(str(b["end"]))
            power = float(b.get("power_w") or 0.0)
        except (KeyError, TypeError, ValueError):
            continue
        hours = max(0.0, (end - start).total_seconds() / 3600.0)
        kwh = power * hours / 1000.0
        total_kwh += kwh
        price = float(b.get("price") or 0.0)
        cost += kwh * price
        try:
            active = bool(start <= now < end)
        except TypeError:  # naive/aware mismatch — honest False
            active = False
        # (#1282) the plan keeps exact watts for its gates; the entity
        # shows whole watts, as it always has
        shown_w = round(power, 0)
        slots.append({
            "start": start.isoformat(),
            "end": end.isoformat(),
            "battery_w": shown_w,
            "ev_w": 0,
            "total_w": shown_w,
            "price": price,
            "active": active,
        })
    if not slots:
        return {}
    return {
        "slots": slots,
        "total_battery_kwh": round(total_kwh, 2),
        "total_ev_kwh": 0.0,
        "total_kwh": round(total_kwh, 2),
        "estimated_cost": round(cost, 3),
    }


def serialize_battery_verdict(decision: Any) -> Optional[dict[str, Any]]:
    """The WHAT half of a SCHEDULED night, shaped for the plan stash.

    Only a SCHEDULED verdict is worth persisting — a reboot mid-block
    outside the evaluation window must still actuate the restored night
    (the scheduler's decision is memory-only; the plan already survives).
    """
    if decision is None:
        return None
    state = getattr(decision, "state", None)
    if getattr(state, "value", state) != "scheduled":
        return None
    return {
        "state": "scheduled",
        "target_soc": float(getattr(decision, "target_soc", 0.0) or 0.0),
        "deficit_kwh": float(getattr(decision, "deficit_kwh", 0.0) or 0.0),
        "charge_power_w": float(
            getattr(decision, "charge_power_w", 0.0) or 0.0),
        "duration_min": int(getattr(decision, "duration_min", 60) or 60),
        # (#1362) the plan built again after a restart keeps the limit
        "max_charge_price": _price_or_none(
            getattr(decision, "max_charge_price", None)),
        # (#1362) a day verdict stays a day verdict across a restart
        "day_deadline": (
            decision.day_deadline.isoformat()
            if isinstance(getattr(decision, "day_deadline", None), datetime)
            else None),
        "evaluated_at": (
            decision.evaluated_at.isoformat()
            if getattr(decision, "evaluated_at", None) else None),
    }


def _price_or_none(value: float | None) -> Optional[float]:
    """(#1362) A finite number as a float, anything else None (no limit)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    value = float(value)
    return value if math.isfinite(value) else None


def _local_time_or_none(value: Any) -> Optional[datetime]:
    """(#1575 r2) A saved ISO time as an aware local time, else None."""
    if not isinstance(value, str) or not value:
        return None
    try:
        at = datetime.fromisoformat(value)
    except ValueError:
        return None
    if at.tzinfo is None:
        return None
    return dt_util.as_local(at)


def _level_or_none(value: Any) -> Optional[float]:
    """(#1575 r2) A saved battery level (0-100 %), else None."""
    level = _price_or_none(value)
    if level is None or not 0.0 <= level <= 100.0:
        return None
    return level


def _verdict_from_payload(payload: Any) -> Optional[SchedulerDecision]:
    """A SCHEDULED verdict from its saved shape (``serialize_battery_verdict``),
    else None. Per-entry repair (the #563 rule): junk is None, never raises."""
    if not isinstance(payload, dict):
        return None
    if payload.get("state") != "scheduled":
        return None
    try:
        evaluated_at = (
            datetime.fromisoformat(str(payload["evaluated_at"]))
            if payload.get("evaluated_at") else None)
        # (#1362) absent (a night verdict, or saved before) = None
        day_deadline = (
            datetime.fromisoformat(str(payload["day_deadline"]))
            if payload.get("day_deadline") else None)
        # (#1575 r2 review) a target that is no level 0-100 % is a broken
        # record: restored, it charged to full until the first plan
        target = _level_or_none(payload.get("target_soc"))
        if target is None:
            return None
        return SchedulerDecision(
            state=SchedulerState.SCHEDULED,
            target_soc=target,
            deficit_kwh=float(payload.get("deficit_kwh", 0.0) or 0.0),
            charge_power_w=float(
                payload.get("charge_power_w", 0.0) or 0.0),
            duration_min=int(payload.get("duration_min", 60) or 60),
            # (#1362) absent (saved before) or junk: no limit, as before
            max_charge_price=_price_or_none(payload.get("max_charge_price")),
            day_deadline=day_deadline,
            reason="restored from the stamped plan (reboot)",
            evaluated_at=evaluated_at,
        )
    except (TypeError, ValueError):
        return None


def restore_battery_verdict(scheduler: Any, payload: Any) -> None:
    """Re-seat a persisted SCHEDULED verdict on the scheduler at boot.

    Per-entry repair (the #563 rule): junk restores to nothing rather
    than raising — the next evaluation window re-derives the WHAT.
    (#1575 r2) The stash is written only when the plan is stamped, so its
    verdict can be older than the one in force at the restart; the
    scheduler's own saved state (``restore_night_state``, applied next)
    replaces it when it was saved in this window.
    """
    verdict = _verdict_from_payload(payload)
    if verdict is None:
        return
    scheduler._decision = verdict
    evaluated_at = verdict.evaluated_at
    day_deadline = verdict.day_deadline
    # (#1575) The charge it was for is still open: after a restart it goes
    # on to its target, as before, and is not stopped under Min deficit.
    # The key in local time: a saved offset from before a clock change
    # would name another moment than tonight's window start.
    if isinstance(scheduler, BatteryChargeScheduler):
        at = dt_util.as_local(evaluated_at) if evaluated_at else dt_util.now()
        day = day_deadline is not None
        scheduler._open_job(scheduler._job_key(at, day), day,
                            scheduler._decision.target_soc)
