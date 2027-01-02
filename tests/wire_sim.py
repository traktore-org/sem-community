"""(#1606) Wire simulator: a house load pattern, through the real chain, to a box.

Chain, every 10 s: house load + the car's draw -> the real ``PeakSlotTracker``
-> ``clamp_to_peak_slot`` -> ``ChargeStability.filter`` -> the real
``ChargerReconciler`` -> a box that does what it was sent. The adapter's last
command changes only when a command is sent, as on the wire.

It reads the tree named by ``SEM_SRC``, so the same file runs on an old tree.
Fields a tree's ``FleetContext`` lacks (``peak_slot_remaining_s``,
``peak_slot_aim_w``) are left out.
"""
from __future__ import annotations

import inspect
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from custom_components.solar_energy_management.coordinator.charge_stability import (
    ChargeStability,
)
from custom_components.solar_energy_management.coordinator.charger_reconciler import (
    ActionKind,
    ChargerReconciler,
    ObservedState,
    desired_from_decision,
)
from custom_components.solar_energy_management.coordinator.charger_types import (
    ChargerDecision,
    ChargerEnergy,
    ChargerIntent,
    ChargerPower,
    ChargerView,
    FleetContext,
)
from custom_components.solar_energy_management.coordinator.decide import (
    clamp_to_peak_slot,
)
from custom_components.solar_energy_management.coordinator.peak_guard import (
    SLOT_S,
    PeakSlotTracker,
    slot_allowed_import_w,
)

HAS_REMAINING = "peak_slot_remaining_s" in inspect.signature(FleetContext).parameters
HAS_AIM = "peak_slot_aim_w" in inspect.signature(FleetContext).parameters
START = datetime(2026, 12, 28, 18, 0, 0, tzinfo=timezone.utc)
DRAW_THRESHOLD_W = 500.0

HouseLoad = Callable[[int], float]  # seconds since start -> house watts


class Adapter:
    """The slice of a charger adapter the stability filter reads."""

    def __init__(self, min_current_a: int = 6, max_current_a: int = 16) -> None:
        self.last_intent: ChargerIntent | None = None
        self.min_current_a = min_current_a
        self.max_current_a = max_current_a

    def actual_charging(self, power: Any) -> bool:
        return bool(power.power_w > DRAW_THRESHOLD_W)


@dataclass
class WireResult:
    """What a run saw. Times are seconds since the run's start."""

    slot_avg_kw: dict[int, float] = field(default_factory=dict)  # slot -> kW
    stops: list[int] = field(default_factory=list)  # car went from drawing to not
    starts: list[int] = field(default_factory=list)  # car went from idle to drawing
    amps_at_start: dict[int, int] = field(default_factory=dict)  # start time -> A


def _fleet(limit_kw: float, tracker: PeakSlotTracker, imp: float,
           night: bool) -> FleetContext:
    allowed = slot_allowed_import_w(limit_kw, tracker.imported_kwh, tracker.elapsed_s)
    kw: dict[str, Any] = {
        "is_night": night, "solar_w": 0.0 if night else 3000.0,
        "min_solar_w": 200.0, "battery_soc": 90.0, "buffer_soc": 70.0,
        "grid_import_w": imp, "peak_slot_allowed_w": allowed,
        "peak_committed_w": 0.0}
    if HAS_REMAINING:
        kw["peak_slot_remaining_s"] = SLOT_S - tracker.elapsed_s
    if HAS_AIM:
        kw["peak_slot_aim_w"] = limit_kw * 1000.0
    return FleetContext(**kw)


def _apply(actions: Any, box: dict[str, Any], adapter: Adapter) -> None:
    """The box does what it was sent."""
    for a in actions:
        if a.kind in (ActionKind.START_AND_WRITE, ActionKind.WRITE_CURRENT):
            box["amps"] = int(a.amps)
            box["relay"] = box["relay"] or a.kind is ActionKind.START_AND_WRITE
            adapter.last_intent = ChargerIntent.CHARGE_AT_AMPS
        elif a.kind is ActionKind.ENABLE:
            box["relay"] = True
        elif a.kind in (ActionKind.DISABLE, ActionKind.PARK_OFF):
            box["relay"], box["amps"] = False, 0
            adapter.last_intent = ChargerIntent.IDLE


def wiresim(house: HouseLoad, *, limit_kw: float = 6.0, mode: str = "always_max",
            night: bool = False, phases: int = 3, amin: int = 6, secs: int = 14400,
            dt: int = 10, start_off: int = 0, surface: bool = False,
            ask_a: int = 16) -> tuple[dict[int, float], list[int], list[int]]:
    """Run ``secs`` seconds; return (slot averages in kW, stop times, start times).

    ``house(t)`` is the house load in W at second ``t`` (without the car).
    ``start_off`` shifts the run against the 15 min slot grid. ``surface`` is a
    box that reports its own relay state.
    """
    r = wire_run(house, limit_kw=limit_kw, mode=mode, night=night, phases=phases,
                 amin=amin, secs=secs, dt=dt, start_off=start_off,
                 surface=surface, ask_a=ask_a)
    return r.slot_avg_kw, r.stops, r.starts


def wire_run(house: HouseLoad, *, limit_kw: float = 6.0, mode: str = "always_max",
             night: bool = False, phases: int = 3, amin: int = 6, secs: int = 14400,
             dt: int = 10, start_off: int = 0, surface: bool = False,
             ask_a: int = 16) -> WireResult:
    """Same as ``wiresim`` with the current at each start as well."""
    stability, adapter = ChargeStability(), Adapter(min_current_a=amin)
    rec = ChargerReconciler(charger_id="wb", heartbeat_s=60.0, idle_disable_threshold=4)
    tracker = PeakSlotTracker()
    watts_per_amp = phases * 230.0
    box: dict[str, Any] = {"amps": 0, "relay": False}
    out, slots = WireResult(), {}  # type: WireResult, dict[int, list[float]]
    for step in range(0, secs, dt):
        t = step + start_off
        now = START + timedelta(seconds=t)
        drawing = box["relay"] and box["amps"] >= amin
        car_w = box["amps"] * watts_per_amp if drawing else 0.0
        imp = house(t) + car_w
        tracker.update(now, imp)
        slots.setdefault(t // int(SLOT_S), []).append(imp)
        view = ChargerView(
            power=ChargerPower(charger_id="wb", power_w=car_w, connected=True,
                               charging=car_w > DRAW_THRESHOLD_W),
            energy=ChargerEnergy(charger_id="wb"), mode=mode,
            config={"ev_min_current": amin, "ev_phases": phases, "ev_voltage": 230,
                    "ev_max_current": 16},
            fleet=_fleet(limit_kw, tracker, imp, night))
        ask = ChargerDecision(
            charger_id="wb", mode=mode, intent=ChargerIntent.CHARGE_AT_AMPS,
            commanded_amps=ask_a, budget_w=ask_a * watts_per_amp,
            reason=f"{mode} {ask_a}A")
        decision = stability.filter(clamp_to_peak_slot(ask, view), view, adapter,
                                    now_ts=float(t))
        desired, amps = desired_from_decision(decision)
        obs = ObservedState(
            charging=car_w > DRAW_THRESHOLD_W, setpoint_a=box["amps"],
            self_charging=False, power_w=car_w,
            enabled=box["relay"] if surface else None, enable_controllable=True,
            contactor_surface=surface, connected=True)
        was = car_w > DRAW_THRESHOLD_W
        _apply(rec.reconcile(desired, amps, obs, float(t),
                             safety_stop=bool(getattr(decision, "safety_stop", False))),
               box, adapter)
        now_draw = box["relay"] and box["amps"] >= amin
        if was and not now_draw:
            out.stops.append(t)
        if not was and now_draw:
            out.starts.append(t)
            out.amps_at_start[t] = int(box["amps"])
    out.slot_avg_kw = {k: sum(v) / len(v) / 1000.0 for k, v in slots.items()}
    return out
