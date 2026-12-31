"""Fail-closed EV actuation gate for the dual per-phase current guard.

The measurement evaluator remains pure in :mod:`dual_phase_guard`.  This module
owns only the small amount of state needed to make its snapshot actionable:
trip immediately, then require several fresh cycles below a lower reset
threshold before EV control is authorised again.
"""
from __future__ import annotations

from . import charger_owner as _SRC  # (#1462) precedence names live in the owner
import logging
import math
from typing import Any, Dict, cast
from collections.abc import Callable

from ..const import DEFAULT_PHASE_GUARD_TOPOLOGY
from . import reason_codes as RC
from .charger_types import ChargerDecision, ChargerIntent, rewrite
from ..features.phase_shed import CHARGERS_FIRST_CYCLES, over_phases, worst_over

_LOGGER = logging.getLogger(__name__)

DEFAULT_RECOVERY_MARGIN_A = 2.0
DEFAULT_RECOVERY_CYCLES = 3
#: (#1420) Per charger: lower the current of a charger another app runs
#: before the guard stops it. Off unless the user turns it on.
LOWER_FIRST_KEY = "phase_guard_lower_first"


def _runtime_config(coord: Any) -> Dict[str, Any]:
    """Copy config and overlay safety-relevant live coordinator state."""
    config = dict(getattr(coord, "config", {}) or {})
    if hasattr(coord, "_observer_mode"):
        config["observer_mode"] = bool(coord._observer_mode)
    return config


class ActivePhaseGuard:
    """Latch and apply the dual-lane guard to charger decisions.

    Enforcement is opt-in.  While blocked, every temporary-idle or charging
    decision is converted to ``DISABLE`` so the reconciler takes its immediate
    stop path instead of its normal idle debounce.  An existing explicit
    ``DISABLE`` decision passes through unchanged.
    """

    def __init__(self) -> None:
        self.control_authorized = False
        self._enforcing = False
        self._recovery_cycles = 0
        self._required_recovery_cycles = DEFAULT_RECOVERY_CYCLES
        self._block_reason = "phase_guard_not_evaluated"
        self._guard_snapshot: Dict[str, Any] = {}
        self._reserved_increase_a = 0.0
        # (#1048) per phase: consecutive cycles over the limit, and the
        # phases that have been over since the latch last cleared
        self._over_cycles: Dict[str, int] = {}
        self._latched_phases: set[str] = set()

    def update(self, guard: Dict[str, Any], config: Dict[str, Any]) -> Dict[str, Any]:
        """Consume one measurement snapshot and return runtime diagnostics."""
        over = over_phases(guard if isinstance(guard, dict) else {})
        self._over_cycles = {p: self._over_cycles.get(p, 0) + 1 for p in over}
        runtime = self._update(guard, config)
        # (#1048) A phase that went over stays latched — its loads stay
        # down, its known loads do not start — until the same recovery the
        # chargers wait for: every margin back for the recovery cycles.
        if self._enforcing and not self.control_authorized:
            self._latched_phases |= set(over)
        else:
            self._latched_phases = set()
        return runtime

    def phase_shed_request(self, *, ev_drawing: bool) -> Dict[str, float]:
        """(#1048) The phases whose LOADS must answer this cycle, by how
        many amps: over their limit, and either no car is drawing (stopping
        the chargers cannot help) or the phase stayed over after the chargers
        were told to stop. Empty unless enforcing: an observing guard sheds
        nothing."""
        if not self._enforcing:
            return {}
        return {
            phase: excess
            for phase, excess in over_phases(self._guard_snapshot).items()
            if not ev_drawing
            or self._over_cycles.get(phase, 0) >= CHARGERS_FIRST_CYCLES
        }

    def yield_override_reason(self, decision: ChargerDecision, *,
                              adapter: Any = None, power: Any = None) -> str:
        """(#1381) Why a yielded charger's stop must go out anyway, or "".

        Only the guard's own stop of a phase measured over its limit counts:
        enforcing (watch-only never acts), the decision rewritten by this
        guard, and a fresh reading above the limit now. A stop for stale
        data or a recovery hold is not a fuse case.

        (#1420) …and only for a charger that may draw. Stopping a charger
        that draws nothing takes no current off the phase, so a charger
        every reading shows idle (``charger_draws_nothing``) gets no
        override: SEM keeps yielding it and sends nothing. Without
        ``adapter``/``power`` the charger is not asked (the stop holds)."""
        if not self._enforcing:
            return ""
        # (#1381, owner S2) The decision says who stopped it; a reason code
        # is a text for people, not a contract between two files.
        from .charger_owner import is_guard_step_down, is_guard_stop
        if is_guard_step_down(decision):
            # (#1420) the guard's lower current for a yielded charger: the
            # one write that goes out instead of the stop
            reason = (f"lowered to {int(decision.commanded_amps)} A, "
                      f"a phase near its limit")
        elif not is_guard_stop(decision):
            return ""
        else:
            worst = worst_over(self._guard_snapshot)
            if worst is None:
                return ""
            phase, current, limit = worst
            reason = f"phase {phase} at {current:.1f} A > {limit:.1f} A"
        if (adapter is not None and power is not None
                and charger_draws_nothing(adapter, power)):
            from ..utils.log_gate import log_on_change
            log_on_change(
                _LOGGER, f"yield-idle:ev:{decision.charger_id}", logging.INFO,
                "phase guard: %s, but %s draws nothing — SEM leaves it "
                "alone", reason, decision.charger_id,
            )
            return ""
        return reason

    @property
    def latched_phases(self) -> frozenset[str]:
        """(#1048) Phases over since the latch last cleared."""
        return frozenset(self._latched_phases)

    @property
    def loads_may_return(self) -> bool:
        """(#1048) A load shed for a phase comes back only after the latch
        clears — the rule that lets the chargers resume, so it does not
        flap."""
        return not self._enforcing or self.control_authorized

    def _update(self, guard: Dict[str, Any], config: Dict[str, Any]) -> Dict[str, Any]:
        self._guard_snapshot = dict(guard) if isinstance(guard, dict) else {}
        # One update is one coordinator cycle.  Allocations made while filtering
        # several chargers below share this per-cycle reservation.
        self._reserved_increase_a = 0.0
        was_enforcing = self._enforcing
        self._enforcing = bool(
            config.get("phase_guard_enabled", False)
            and config.get("phase_guard_enforcement_enabled", False)
            and not config.get("observer_mode", False)
        )
        if self._enforcing and not was_enforcing:
            # Enabling enforcement is itself a safety transition: never inherit
            # the observer path's pass-through authorization.
            self.control_authorized = False
            self._recovery_cycles = 0
        if not self._enforcing:
            self.control_authorized = True
            self._recovery_cycles = 0
            snapshot = dict(guard) if isinstance(guard, dict) else {}
            snapshot.update(
                mode=(
                    "observer"
                    if config.get("phase_guard_enabled", False)
                    else "disabled"
                ),
                read_only=True,
                control_authorized=True,
                recovery_cycles=0,
            )
            return snapshot

        try:
            recovery_margin = float(
                config.get(
                    "phase_guard_recovery_margin_a", DEFAULT_RECOVERY_MARGIN_A
                )
            )
            required_cycles = int(
                config.get("phase_guard_recovery_cycles", DEFAULT_RECOVERY_CYCLES)
            )
        except (TypeError, ValueError):
            recovery_margin = DEFAULT_RECOVERY_MARGIN_A
            required_cycles = DEFAULT_RECOVERY_CYCLES

        if (
            not math.isfinite(recovery_margin)
            or recovery_margin < 0
            or required_cycles < 1
        ):
            self.control_authorized = False
            self._recovery_cycles = 0
            self._block_reason = "invalid_enforcement_configuration"
            self._required_recovery_cycles = max(1, required_cycles)
            return self._runtime_snapshot(guard, "enforcing_blocked")

        self._required_recovery_cycles = required_cycles
        topology = (
            str(guard.get("topology", DEFAULT_PHASE_GUARD_TOPOLOGY))
            if isinstance(guard, dict)
            else ""
        )
        valid_snapshot = (
            isinstance(guard, dict)
            and isinstance(guard.get("grid"), dict)
            and (
                topology == "grid_only"
                or isinstance(guard.get("inverter"), dict)
            )
            and "safe" in guard
            and "data_fresh" in guard
        )
        if not valid_snapshot:
            self.control_authorized = False
            self._recovery_cycles = 0
            self._block_reason = "phase_guard_snapshot_invalid"
            return self._runtime_snapshot(guard, "enforcing_blocked")

        if not bool(guard.get("safe")) or not bool(guard.get("data_fresh")):
            self.control_authorized = False
            self._recovery_cycles = 0
            self._block_reason = str(guard.get("stop_reason") or "phase_guard_unsafe")
            return self._runtime_snapshot(guard, "enforcing_blocked")

        if self.control_authorized:
            self._block_reason = ""
            return self._runtime_snapshot(guard, "enforcing_armed")

        if self._all_required_margins_at_least(guard, recovery_margin):
            self._recovery_cycles += 1
        else:
            self._recovery_cycles = 0

        if self._recovery_cycles >= required_cycles:
            self.control_authorized = True
            self._block_reason = ""
            return self._runtime_snapshot(guard, "enforcing_armed")

        self._block_reason = (
            f"recovery_hold:{self._recovery_cycles}/{required_cycles}"
            if self._recovery_cycles
            else f"recovery_margin_below:{recovery_margin:g}A"
        )
        return self._runtime_snapshot(guard, "enforcing_recovery")

    def filter_decision(
        self, decision: ChargerDecision, *, adapter: Any = None, power: Any = None,
        believed_phases: Any = None, lower_first: bool = False,
        live_setpoint_a: Any = None,
    ) -> ChargerDecision:
        """Apply the latch and clamp charging increases to verified headroom.

        (#1420) ``lower_first``: this charger is run by another app ("SEM
        yields") and its user asked the guard to lower its current before it
        stops it. ``live_setpoint_a`` is the current the box is set to now
        (read back from its current number, never guessed)."""
        if not self._enforcing:
            return decision
        if decision.intent is ChargerIntent.DISABLE:
            return decision
        if decision.intent is ChargerIntent.RELEASE:
            # (#898) hands-off is never converted into a stop: an off charger
            # is not SEM's to police, authorised or not.
            return decision
        if (lower_first and decision.intent is ChargerIntent.IDLE
                and decision.reason_code == RC.CHARGER_YIELDED):
            lowered = self._step_down_yielded(
                decision, adapter, power, believed_phases, live_setpoint_a)
            if lowered is not None:
                return cast("ChargerDecision", lowered)
        if not self.control_authorized:
            return self._disable_decision(decision, self._block_reason)
        if decision.intent is ChargerIntent.IDLE:
            return decision
        if decision.intent not in (
            ChargerIntent.CHARGE_AT_AMPS,
            ChargerIntent.CHARGE_MAX,
        ):
            return self._disable_decision(decision, "unsupported_charge_intent")  # type: ignore[unreachable]  # every intent is answered above; this line is for a new one

        context = self._actuation_context(adapter, power, believed_phases)
        min_margin = self._minimum_required_margin()
        if context is None or min_margin is None:
            return self._disable_decision(decision, "context_missing")

        phases, voltage, minimum_a, maximum_a, current_a = context
        required_phases = self._required_phase_keys(self._guard_snapshot)
        # A one-phase charger on a three-phase monitored supply is valid.  It is
        # conservatively clamped by the smallest measured phase/lane margin.
        # The unsafe inverse (three-phase charger with only L1 monitored) stops.
        if required_phases is None or phases > len(required_phases):
            return self._disable_decision(decision, "phase_count_mismatch")
        if decision.intent is ChargerIntent.CHARGE_MAX:
            desired_a: float
            desired_a = maximum_a
        else:
            try:
                desired_a = float(decision.commanded_amps)
            except (TypeError, ValueError):
                return self._disable_decision(decision, "context_invalid")
            if not math.isfinite(desired_a) or desired_a < 0:
                return self._disable_decision(decision, "context_invalid")
            desired_a = min(desired_a, maximum_a)

        # This is deliberately an increase clamp, not a second ramp controller.
        # A snapshot that is already unsafe is stopped above; while safe, SEM's
        # stabilizer owns gradual current changes and this final gate only limits
        # new demand to measured shared headroom.
        available_increase_a = max(0.0, min_margin - self._reserved_increase_a)
        max_safe_a = math.floor(current_a + available_increase_a + 1e-9)
        target_a = int(min(desired_a, max_safe_a))

        if target_a < minimum_a:
            return self._disable_decision(decision, "headroom_below_minimum")

        granted_increase_a = max(0.0, target_a - current_a)
        self._reserved_increase_a += granted_increase_a

        # Preserve the original immutable decision when no clamp is needed.
        if desired_a <= max_safe_a:
            return decision
        return cast("ChargerDecision", rewrite(
            decision,
            intent=ChargerIntent.CHARGE_AT_AMPS,
            commanded_amps=target_a,
            budget_w=float(target_a * phases * voltage),
            bridgeable=False,
            reason=(
                f"{decision.reason}; phase guard clamped to {target_a}A "
                f"(headroom {available_increase_a:.2f}A)"
            ),
            reason_code=RC.CHARGER_PHASE_SLOW, reason_params={},
            source=_SRC.SRC_PHASE_GUARD, klass=_SRC.CommandClass.SAFETY,   # (#1381) CommandClass.SAFETY
        ))

    def _step_down_yielded(self, decision: ChargerDecision, adapter: Any,
                           power: Any, believed_phases: Any,
                           live_setpoint_a: Any) -> Any:
        """(#1420) The lower current for a yielded charger near or over a
        phase limit, or None (room, or even the minimum is too much — the
        stop below applies). Only ever DOWN from what the box is set to now,
        never below the charger's minimum."""
        from .guard_hand_back import _phase_margins
        margins = _phase_margins(self._guard_snapshot)
        if not margins:
            return None
        phase = min(margins, key=cast("Callable[[str], float]", margins.get))
        need_a = DEFAULT_RECOVERY_MARGIN_A - margins[phase]
        if need_a <= 0:
            return None
        if adapter is None or power is None or charger_draws_nothing(adapter, power):
            return None
        try:
            prior_a = float(live_setpoint_a)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(prior_a) or prior_a <= 0:
            return None
        context = self._actuation_context(adapter, power, believed_phases)
        if context is None:
            return None
        phases, voltage, minimum_a, _maximum_a, current_a = context
        target_a = math.floor(min(current_a, prior_a) - need_a + 1e-9)
        if target_a < minimum_a or target_a >= prior_a - 0.5:
            return None
        return rewrite(
            decision,
            intent=ChargerIntent.CHARGE_AT_AMPS,
            commanded_amps=int(target_a),
            budget_w=float(target_a * phases * voltage),
            bridgeable=False,
            reason=(f"phase guard: phase {phase} near its limit — lowered "
                    f"the current of a charger another app runs to "
                    f"{int(target_a)} A"),
            reason_code=RC.CHARGER_PHASE_SLOW, reason_params={},
            source=_SRC.SRC_PHASE_GUARD, klass=_SRC.CommandClass.SAFETY,   # (#1381) CommandClass.SAFETY
        )

    def filter(self, decision: ChargerDecision, *, adapter: Any = None,
               power: Any = None, believed_phases: Any = None) -> ChargerDecision:
        """Alias of :meth:`filter_decision` — the name the other decision
        filters use (``ChargeStability.filter``), so callers and tests can
        treat the guard as one more filter in the chain."""
        return self.filter_decision(
            decision, adapter=adapter, power=power, believed_phases=believed_phases,
        )

    @staticmethod
    def _disable_decision(decision: ChargerDecision, reason: str) -> ChargerDecision:
        return cast("ChargerDecision", rewrite(
            decision,
            intent=ChargerIntent.DISABLE,
            commanded_amps=0,
            budget_w=0.0,
            bridgeable=False,
            reason=f"phase guard: {reason} — immediate EV stop",
            reason_code=RC.CHARGER_PHASE_STOP, reason_params={},
            source=_SRC.SRC_PHASE_GUARD, klass=_SRC.CommandClass.SAFETY,   # (#1381) CommandClass.SAFETY
        ))

    @staticmethod
    def _actuation_context(adapter: Any, power: Any,
                           believed_phases: Any = None) -> tuple[int, float, int, int, float] | None:
        try:
            # (#804 B4d, #843) A 3→1 switch lands the whole load on ONE
            # conductor — same watts, 3x the per-phase amps — and nameplate
            # config cannot see it. The live belief (estimate_active_phases)
            # overrides the nameplate; absent belief falls back, so installs
            # without phase switching are untouched byte-for-byte.
            phases = int(believed_phases) if believed_phases in (1, 3) \
                else int(adapter.phases)
            voltage = float(adapter.voltage)
            minimum_a = int(adapter.min_current_a)
            maximum_a = int(adapter.max_current_a)
            power_w = float(power.power_w)
        except (AttributeError, TypeError, ValueError):
            return None
        if (
            phases not in (1, 3)
            or not math.isfinite(voltage)
            or voltage <= 0
            or minimum_a < 0
            or maximum_a < minimum_a
            or not math.isfinite(power_w)
            or power_w < 0
        ):
            return None
        # The power-derived current can lag a just-issued charger write by one
        # or more coordinator cycles. Use it as the baseline for incremental
        # headroom accounting, never as an authoritative command floor;
        # treating it as one could re-issue an unsafe current while a reduction
        # is still settling.
        current_a = power_w / (phases * voltage)
        if not math.isfinite(current_a):
            return None
        return phases, voltage, minimum_a, maximum_a, current_a

    def _minimum_required_margin(self) -> float | None:
        guard = self._guard_snapshot
        topology = str(guard.get("topology", DEFAULT_PHASE_GUARD_TOPOLOGY))
        lane_names = ("grid",) if topology == "grid_only" else ("grid", "inverter")
        required_phases = self._required_phase_keys(guard)
        if required_phases is None:
            return None
        margins = []
        for lane_name in lane_names:
            lane = guard.get(lane_name)
            if not isinstance(lane, dict) or set(lane) != set(required_phases):
                return None
            for phase in required_phases:
                value = lane[phase].get("margin_a") if isinstance(lane[phase], dict) else None
                if value is None:
                    return None
                try:
                    margin = float(value)
                except (TypeError, ValueError):
                    return None
                if not math.isfinite(margin) or margin < 0:
                    return None
                margins.append(margin)
        return min(margins) if margins else None

    def _runtime_snapshot(self, guard: Any, mode: str) -> Dict[str, Any]:
        snapshot = dict(guard) if isinstance(guard, dict) else {}
        snapshot.update(
            mode=mode,
            read_only=False,
            control_authorized=self.control_authorized,
            recovery_cycles=self._recovery_cycles,
        )
        if not self.control_authorized:
            snapshot["stop_reason"] = self._block_reason
            snapshot["safe"] = bool(snapshot.get("safe", False))
            snapshot["data_fresh"] = bool(snapshot.get("data_fresh", False))
        return snapshot

    @staticmethod
    def _all_required_margins_at_least(
        guard: Dict[str, Any], recovery_margin: float
    ) -> bool:
        topology = str(guard.get("topology", DEFAULT_PHASE_GUARD_TOPOLOGY))
        lane_names = ("grid",) if topology == "grid_only" else ("grid", "inverter")
        required_phases = ActivePhaseGuard._required_phase_keys(guard)
        if required_phases is None:
            return False
        for lane_name in lane_names:
            lane = guard.get(lane_name)
            if not isinstance(lane, dict) or set(lane) != set(required_phases):
                return False
            for phase in required_phases:
                margin = lane[phase].get("margin_a") if isinstance(lane[phase], dict) else None
                if margin is None:
                    return False
                try:
                    value = float(margin)
                    if not math.isfinite(value) or value < recovery_margin:
                        return False
                except (TypeError, ValueError):
                    return False
        return True

    @staticmethod
    def _required_phase_keys(guard: Dict[str, Any]) -> tuple[str, ...] | None:
        """Return monitored phase keys; legacy snapshots default to three phases."""
        raw_phase_count = guard.get("phase_count", 3)
        try:
            numeric_phase_count = float(raw_phase_count)
            if (
                isinstance(raw_phase_count, bool)
                or not math.isfinite(numeric_phase_count)
                or not numeric_phase_count.is_integer()
            ):
                return None
            phase_count = int(numeric_phase_count)
        except (TypeError, ValueError):
            return None
        if phase_count not in {1, 3}:
            return None
        return tuple(f"l{phase}" for phase in range(1, phase_count + 1))


def update_active_phase_guard(coord: Any) -> Dict[str, Any]:
    """Evaluate and latch the guard exactly once for the current coordinator cycle."""
    from .dual_phase_guard import evaluate_dual_phase_guard

    enforcer = getattr(coord, "_active_phase_guard", None)
    if not isinstance(enforcer, ActivePhaseGuard):
        enforcer = ActivePhaseGuard()
        coord._active_phase_guard = enforcer
    config = _runtime_config(coord)
    if not config.get("phase_guard_enabled", False):
        runtime = enforcer.update({}, config)
        coord._phase_guard_snapshot = runtime
        return runtime
    try:
        raw = evaluate_dual_phase_guard(coord.hass.states, config)
    except Exception:  # noqa: BLE001 — safety boundary must fail closed
        _LOGGER.exception("Phase-guard measurement evaluation failed")
        topology = str(
            config.get("phase_guard_topology", DEFAULT_PHASE_GUARD_TOPOLOGY)
        )
        raw = {
            "mode": "observer",
            "topology": topology,
            "read_only": True,
            "safe": False,
            "data_fresh": False,
            "stop_reason": "phase_guard_evaluation_failed",
            "grid": {},
            "inverter": {},
        }
    runtime = enforcer.update(raw, config)
    coord._phase_guard_snapshot = runtime
    return runtime


def charger_draws_nothing(adapter: Any, power: Any) -> bool:
    """(#1420) Does every reading say this charger draws nothing now?

    True only when all agree: the brand's charging flag is off; the
    adapter's own answer (a cloud brand's status first, its power lags) is
    no; this charger's smoothed power and the raw state of its own power
    sensor are both at most the brand's handshake draw. The raw state
    counts because the smoothing lags a start by a cycle. Any reading that
    is missing, dark or not a number answers False — then the guard's stop
    goes out as before. Reads this charger only, never the fleet."""
    try:
        threshold = float(adapter.handshake_power_w)
        smoothed = float(power.power_w)
    except (AttributeError, TypeError, ValueError):
        return False
    if not (math.isfinite(threshold) and math.isfinite(smoothed)):
        return False
    if threshold < 0 or abs(smoothed) > threshold:
        return False
    if getattr(power, "charging", True) is not False:
        return False
    actual = getattr(adapter, "actual_charging", None)
    if not callable(actual):
        return False
    try:
        if actual(power) is not False:
            return False
    except Exception:  # noqa: BLE001 — no answer is not "idle"
        return False
    dev = getattr(adapter, "_device", None)
    entity = getattr(dev, "power_entity_id", None)
    hass = getattr(dev, "hass", None)
    if not isinstance(entity, str) or not entity or hass is None:
        return False
    try:
        from .units import power_state_to_watts
        raw = power_state_to_watts(hass.states.get(entity))
    except Exception:  # noqa: BLE001 — no reading is not "idle"
        return False
    if not isinstance(raw, (int, float)) or isinstance(raw, bool):
        return False
    return math.isfinite(raw) and abs(raw) <= threshold


def yield_override_reason(coord: Any, decision: ChargerDecision, *,
                          adapter: Any, power: Any, yielded: bool) -> str:
    """(#1381) The guard's reason to stop a yielded charger anyway, or "".
    (#1420) ``adapter`` and ``power`` are THIS charger's: one that draws
    nothing gets no stop. A charger SEM steers needs no override (its own
    stop goes out as always), so it is not asked."""
    if not yielded:
        return ""
    enforcer = getattr(coord, "_active_phase_guard", None)
    if not isinstance(enforcer, ActivePhaseGuard):
        return ""
    return enforcer.yield_override_reason(decision, adapter=adapter, power=power)


def filter_charger_decision(
    coord: Any, decision: ChargerDecision, *, adapter: Any = None, power: Any = None,
    believed_phases: Any = None, charger_cfg: Any = None,
) -> ChargerDecision:
    """Apply the cached guard state; fail closed if enforcement skipped evaluation.

    (#1420) ``charger_cfg``: this charger's settings — its
    ``phase_guard_lower_first`` switch, read here with the box's current
    setting (read back from its current number) and SEM's "the other app
    raised it again" hold-off from the hand-back."""
    enforcer = getattr(coord, "_active_phase_guard", None)
    if not isinstance(enforcer, ActivePhaseGuard):
        enforcer = ActivePhaseGuard()
        coord._active_phase_guard = enforcer
    config = _runtime_config(coord)
    if not config.get("phase_guard_enabled", False):
        runtime = enforcer.update({}, config)
        coord._phase_guard_snapshot = runtime
    elif not hasattr(coord, "_phase_guard_snapshot"):
        runtime = enforcer.update({}, config)
        coord._phase_guard_snapshot = runtime
    lower_first, live = False, None
    if isinstance(charger_cfg, dict) and charger_cfg.get(LOWER_FIRST_KEY):
        from .guard_hand_back import lower_held
        cid = getattr(decision, "charger_id", None)
        dev = getattr(adapter, "_device", None)
        ent = getattr(dev, "current_entity_id", None)
        hass = getattr(coord, "hass", None)
        if (isinstance(ent, str)
                and ent.split(".", 1)[0] in ("number", "input_number")
                and hass is not None):
            try:
                live = getattr(hass.states.get(ent), "state", None)
            except Exception:  # noqa: BLE001 — no reading, no step-down
                live = None
        lower_first = not lower_held(coord, cid, live)
    return enforcer.filter_decision(decision, adapter=adapter, power=power,
                                    believed_phases=believed_phases,
                                    lower_first=lower_first,
                                    live_setpoint_a=live)
