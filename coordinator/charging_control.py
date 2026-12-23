"""The fleet charging state name shown in the UI.

``ChargingStateMachine`` names what the fleet does for
``sensor.sem_charging_state`` and the two status sensors: a day name from
the charging context, a night name from the night lane. It decides
nothing: each charger's command is ``decide(view)`` (``decide.py``), and
the night gate the loop asks is ``ev_night_targets.NightLane`` (#1530).
With one charger the published name is that charger's own, said from its
decision; this name is published for a fleet of several, or of none.

``ChargingContext`` carries the cycle's fleet figures for the state name,
the budget sensors and the decision log.
"""
from __future__ import annotations

import logging
from typing import Dict, Any, Optional
from dataclasses import dataclass, field

from homeassistant.core import HomeAssistant

from ..const import (
    ChargingState,
    DEFAULT_BATTERY_PRIORITY_SOC,
)
from ..utils.time_manager import TimeManager

from ..utils.log_gate import log_on_change
from .ev_night_targets import NightLane, NightModeVote, read_night_lane

_LOGGER = logging.getLogger(__name__)


def _cw(watts) -> int:
    """(#829) A live watt figure for a REASON string, in 100 W steps.

    Reasons explain a decision; they ride the attributes of
    ``sensor.sem_charging_state`` and were formatted with the raw reading
    (``solar=550W < 1000W``), so the text — and therefore the recorder row and
    the attribute blob — changed every 10 s cycle: 8,641 rows and ~1,400
    distinct blobs a day on the rig. ``solar=500W < 1000W`` explains exactly
    as much and changes only when the situation does. The live value itself
    is on sensor.sem_solar_power, where a chart belongs.
    """
    try:
        return int(round(float(watts or 0.0) / 100.0) * 100)
    except (TypeError, ValueError):
        return 0


@dataclass
class ChargingContext:
    """Context data for charging decisions.

    Built by SEMCoordinator._build_charging_context() each cycle; read by
    the night lane, the state name and the published budget figures.

    Attributes:
        ev_connected: EV plug detected.
        ev_charging: EV currently drawing power.
        battery_soc: Home battery state of charge (%).
        battery_too_low: SOC below minimum threshold (EV blocked).
        battery_needs_priority: SOC below priority threshold (surplus → battery first).
        calculated_current: EV budget expressed as current (A), from FlowCalculator.
        excess_solar: Solar minus home minus battery charge (W), can be negative.
        available_power: EV power budget (W), from
            FlowCalculator.calculate_canonical_ev_budget().net_w (the
            unified per-cycle canonical budget — Phase D.2 / v1.6.2).
        daily_target_reached: Remaining EV need <= 0.1 kWh (SOC-based or kWh-based).
        daily_ev_energy: Today's accumulated EV energy (kWh).
        daily_ev_energy_offset: EV energy from offset utility meter (kWh), 0 if unused.
        remaining_ev_energy: Remaining EV need (kWh), from vehicle SOC or daily target.
        charging_strategy: Strategy from SOC zone logic — one of:
            "solar_only", "battery_assist", "night_grid", "idle",
            "disabled". ``"disabled"`` is the explicit-off intent
            (charge_mode=off) and routes the state machine to
            SOLAR_IDLE → actuator stop_session(); ``"idle"`` is the
            transient pause (Zone 1, solar<200W, target met) which
            stays in CHARGING_ALLOWED (warm, waiting for surplus).
            The legacy ``"min_pv"`` + ``"now"`` values were retired
            in #305 (producer) and #308 (consumer).
        charging_strategy_reason: Human-readable explanation of strategy choice.
        night_target_kwh: Night charging target (kWh), may be forecast-adjusted if enabled.
            For night mode, remaining is derived from this field directly.
        soc_limit_active: When True, stop surplus (solar) charging (#245).
            Set when the Max ceiling is reached (remaining-to-Max <= 0.1). Max
            defaults to full, so by default this only fires at car-full.
            Only gates the solar state machine — night mode uses night_target_kwh directly.
    """
    # EV status
    ev_connected: bool = False
    ev_charging: bool = False

    # Battery status
    battery_soc: float = 0.0
    battery_too_low: bool = False
    battery_needs_priority: bool = False

    # Power calculations
    calculated_current: float = 0.0
    excess_solar: float = 0.0
    available_power: float = 0.0
    # (#657) Is there meaningful sun right now — the same
    # ``solar_w >= min_solar_w`` threshold ``decide.py`` uses to call the sun
    # gone. The state machine doesn't read it; it exists so the EV status
    # sensor can say WHY charging is or isn't happening. That attribute used
    # to read a ``coordinator.data`` key nothing ever wrote.
    solar_sufficient: bool = False

    # Targets
    daily_target_reached: bool = False
    daily_ev_energy: float = 0.0
    daily_ev_energy_offset: float = 0.0
    remaining_ev_energy: float = 0.0

    # Mode flags
    charging_strategy: str = "idle"
    charging_strategy_reason: str = ""
    # (#1321) The primary charger's reason as a code + numbers, so a card
    # can say it in the user's language. Recorded only; no decider reads it.
    charging_strategy_reason_code: str = ""
    charging_strategy_reason_params: Dict[str, Any] = field(default_factory=dict)

    # Canonical strategy (EVBudgetStrategy.value string) — the input the
    # canonical EV budget calc consumed in this cycle. Distinct from
    # ``charging_strategy`` (which is now the ChargerIntent enum value
    # post arch-rewrite — "idle" / "charge_at_amps" / "charge_max" /
    # "disable" — the actuator command). The canonical strategy is the
    # *intent* in EV-budget terms ("solar_only" / "battery_assist" /
    # "self_consumption" / "now" / "min_pv" / "idle"). Exposed so the
    # scenario harness and any future consumer can pin the budget-input
    # decision without re-deriving the mapping (the v1.6.2 vacuous-pass
    # class). Default "idle" mirrors ``charging_strategy``.
    canonical_strategy: str = "idle"

    # Night charging context
    night_target_kwh: float = 0

    # Surplus limit: when True, stop ALL charging (including surplus) at target
    soc_limit_active: bool = False

    # Target-time deadline (#246) + tariff-optimized timing (#247).
    # night_deadline_amps: current floor (A) to reach Min by the deadline (0 = none).
    # night_deadline_active: deadline is forcing current above the gentle ramp.
    # night_tariff_wait: tariff mode wants to idle now and charge in a cheaper window.
    # night_deadline_reachable: Min can still be met by the deadline at max current.
    night_deadline_amps: int = 0
    # (#630) peak-managed plain top-up rate (0 = fall back to Min floor).
    night_top_up_amps: int = 0
    night_deadline_active: bool = False
    night_tariff_wait: bool = False
    night_deadline_reachable: bool = True
    # (#1308) the floor above was made by day, to finish by the departure.
    night_departure_floor: bool = False


class ChargingStateMachine:
    """Names the fleet charging state, by day and by night. Display only."""

    def __init__(self, hass: HomeAssistant, config: Dict[str, Any], time_manager: TimeManager):
        """Initialize charging state machine."""
        self.hass = hass
        self.config = config
        self.time_manager = time_manager

        # State tracking
        self._current_state = ChargingState.IDLE
        self._last_charging_current: float = 0.0

        # Session tracking for solar mode
        self._battery_initial_check_done = False
        self._ev_session_allowed = False

        # (#290) The two-cycle vote, for a machine used on its own. In the
        # cycle the coordinator owns the vote and hands the lane in.
        self._night_vote = NightModeVote()

    @property
    def current_state(self) -> str:
        """Get current charging state."""
        return self._current_state

    @property
    def last_charging_current(self) -> float:
        """Get last applied charging current."""
        return self._last_charging_current

    def update_state(self, context: ChargingContext,
                     lane: Optional[NightLane] = None) -> str:
        """The fleet state name for this cycle.

        ``lane`` is the cycle's night lane, read by the coordinator before
        this call (#1530). Without one the machine reads its own.
        """
        if lane is None:
            lane = self._own_lane(
                context, night=bool(self.time_manager.is_night_mode()))
        if lane.night:
            new_state = self._night_state_machine(context, lane)
        else:
            new_state = self._solar_state_machine(context)

        old_state = self._current_state
        self._current_state = new_state

        if old_state != new_state:
            _LOGGER.info(f"Charging state changed: {old_state} -> {new_state}")

        return new_state

    def _solar_state_machine(self, ctx: ChargingContext) -> str:
        """Solar EV charging state machine — active from sunrise to sunset.

        Decision priority:
        1. EV not connected → SOLAR_IDLE
        2. Battery too low → SOLAR_PAUSE_LOW_BATTERY
        3. Min+PV strategy → SOLAR_MIN_PV
        4. Target reached (low surplus) → SOLAR_TARGET_REACHED
        5. Battery-assist strategy → SOLAR_SUPER_CHARGING (battery-assisted solar)
        6. Battery priority gate → SOLAR_WAITING_BATTERY_PRIORITY
        7. Surplus available → SOLAR_CHARGING_ACTIVE
        8. Waiting → SOLAR_CHARGING_ALLOWED or SOLAR_WAITING_BATTERY_PRIORITY

        Args:
            ctx: Charging context with strategy, battery, and power data.

        Returns:
            ChargingState string for the current cycle.
        """
        # Check EV connection first
        if not ctx.ev_connected:
            self._battery_initial_check_done = False
            self._ev_session_allowed = False
            return ChargingState.SOLAR_IDLE

        # Explicit-off intent (charge_mode=off → strategy="disabled")
        # terminates the session rather than holding in CHARGING_ALLOWED
        # with budget=0. Distinct from generic "idle" (which can be
        # transient — Zone 1 battery priority, solar<200W, target met).
        # Observed during the v1.6.3 PROD soak: KEBA's contactor stayed
        # closed when only the setpoint was zeroed, because the actuator's
        # CHARGING_ALLOWED path never calls stop_session(). SOLAR_IDLE
        # routes through ev_control.py's TERMINAL STATES branch which
        # invokes stop_session() → keba.disable. Matches the not-connected
        # reset above so a later mode flip back to a charging mode replays
        # the normal enable-delay warmup.
        if ctx.charging_strategy == "disabled":
            self._battery_initial_check_done = False
            self._ev_session_allowed = False
            return ChargingState.SOLAR_IDLE

        # Battery too low - critical safety check
        if ctx.battery_too_low:
            _LOGGER.info(f"Solar: Paused - battery too low ({ctx.battery_soc:.0f}%)")
            return ChargingState.SOLAR_PAUSE_LOW_BATTERY

        # Surplus ceiling — stop solar charging once the Max ceiling is reached (#245).
        # Night mode does NOT need this gate — it stops via night_target_kwh <= 0.1
        # (the Min floor), already SOC-aware through _calculate_remaining_need().
        if ctx.soc_limit_active:
            return ChargingState.SOLAR_TARGET_REACHED

        # The ``"now"`` and ``"min_pv"`` consumer branches were dropped in
        # v1.6.10 (#308). Post-#305 the strategy producer
        # ``_determine_charging_strategy`` only emits ``solar_only`` /
        # ``battery_assist`` / ``night_grid`` / ``idle`` / ``disabled`` —
        # neither ``"now"`` nor ``"min_pv"`` is reachable in production.
        # ``ChargingState.SOLAR_MIN_PV`` is still alive via the
        # ``night_grid`` → ``EVBudgetStrategy.MIN_PV`` mapping in the
        # canonical-budget producer.

        # Daily target only limits night (grid) charging, not solar.
        # Solar surplus is free — always charge if available.

        # Battery-assisted mode: forecast says solar won't cover EV need,
        # but battery can bridge the deficit.
        if ctx.charging_strategy == "battery_assist":
            self._battery_initial_check_done = True
            self._ev_session_allowed = True
            return ChargingState.SOLAR_SUPER_CHARGING

        # Initial battery check for normal solar charging (surplus-only)
        battery_priority_soc = self.config.get("battery_priority_soc", DEFAULT_BATTERY_PRIORITY_SOC)
        if not self._battery_initial_check_done:
            if ctx.battery_soc >= battery_priority_soc:
                self._battery_initial_check_done = True
                self._ev_session_allowed = True
                _LOGGER.info(
                    f"Solar: Battery priority met ({ctx.battery_soc:.0f}% >= {battery_priority_soc}%), "
                    f"EV session allowed"
                )
            else:
                log_on_change(   # (#762) transition-gated
                    _LOGGER, "solar_wait_batt", logging.DEBUG,
                    f"Solar: Waiting for battery priority ({ctx.battery_soc:.0f}% < {battery_priority_soc}%)"
                )
                return ChargingState.SOLAR_WAITING_BATTERY_PRIORITY

        # Normal solar charging — pure surplus from SurplusController
        if ctx.calculated_current > 0:
            if (self._ev_session_allowed or
                (self._current_state == ChargingState.SOLAR_CHARGING_ACTIVE and
                 not ctx.battery_needs_priority)):
                return ChargingState.SOLAR_CHARGING_ACTIVE

        # Waiting for better solar conditions
        log_on_change(   # (#762) 125 near-identical lines/day; digits stripped
            _LOGGER, "solar_wait", logging.DEBUG,
            f"Solar: Waiting — calculated_current={ctx.calculated_current:.1f}A, "
            f"excess_solar={_cw(ctx.excess_solar)}W, "
            f"battery_soc={ctx.battery_soc:.0f}%, "
            f"session_allowed={self._ev_session_allowed}, "
            f"daily_ev={ctx.daily_ev_energy:.1f}kWh, "
            f"target_reached={ctx.daily_target_reached}"
        )
        if self._ev_session_allowed:
            return ChargingState.SOLAR_CHARGING_ALLOWED
        return ChargingState.SOLAR_WAITING_BATTERY_PRIORITY

    def _night_state_machine(self, ctx: ChargingContext,
                             lane: Optional[NightLane] = None) -> str:
        """The night state name, said from the night lane (#1530).

        The lane is the cycle's own input (``ev_night_targets.NightLane``);
        this only names it for the screen. Nothing reads the name back as
        a gate.
        """
        if lane is None:
            lane = self._own_lane(ctx, night=True)
        if not lane.car_connected:
            return ChargingState.NIGHT_IDLE

        # (#255) Night charging is on when ANY charger's mode charges at
        # night; the per-charger loop leaves out the chargers that do not.
        if not lane.mode_charges:
            return ChargingState.NIGHT_DISABLED

        log_on_change(   # (#762) per-cycle at night; the number wobbles
            _LOGGER, "night_remaining", logging.DEBUG,
            "Night charging: remaining=%.1fkWh",
            lane.target_kwh,
        )

        if lane.target_reached:
            return ChargingState.NIGHT_TARGET_REACHED

        # Tariff-optimized (#247): idle until a cheap window. The Min floor is
        # still guaranteed before the deadline — the planner only sets this flag
        # when waiting can still meet Min in time (else it charges regardless).
        if lane.tariff_wait:
            return ChargingState.TARIFF_WAITING_FOR_CHEAP

        return ChargingState.NIGHT_CHARGING_ACTIVE

    def _own_lane(self, ctx: ChargingContext, night: bool) -> NightLane:
        """The lane read here, for a machine used on its own. The cycle
        reads the lane itself and hands it in: one read per cycle."""
        return read_night_lane(
            night=night, context=ctx, vote=self._night_vote,
            config=self.config, hass=self.hass)

    def reset_session(self) -> None:
        """Reset session tracking for new charging session."""
        self._battery_initial_check_done = False
        self._ev_session_allowed = False
        self._current_state = ChargingState.IDLE


