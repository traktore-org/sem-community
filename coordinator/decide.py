"""Pure ``decide(view) → ChargerDecision`` (Step 3 of the
arch/multi-charger-primary migration).

One pure function per cycle per charger. Replaces the chain
``_determine_charging_strategy + _build_charging_context +
ChargingStateMachine.update_state`` that pre-architecture
threaded through three modules with implicit contracts.

Properties of this design:

1. **Pure** — no ``self``, no HA calls, no clock reads. Input
   ``ChargerView``, output ``ChargerDecision``. Same input always
   produces the same output (modulo the explicit time field on
   ``FleetContext.is_night``).

2. **One mode = one strategy class** — the five ``EV_CHARGE_MODES``
   each get a ``ModeStrategy`` subclass. The strategy/state-machine
   disagreement class (#346) cannot exist by construction: each
   mode owns its full decision path.

3. **No re-derivation of mode** — ``view.mode`` is already
   resolved upstream via ``effective_charge_mode_for``. The mode
   strategies don't re-read config to determine mode.

4. **Conservation by construction** — every code path returns a
   ``ChargerDecision`` (no implicit fallthrough). The conservation
   tests in Step 8 verify intent-vs-outcome agreement.

This module does NOT yet replace ``_determine_charging_strategy``
in production — Step 4 wires the adapter, Step 6 wires the data
model. Until then this is exercised only by its own tests.
"""
from __future__ import annotations

from . import charger_owner as _SRC  # (#1462) precedence names live in the owner
import logging
from abc import ABC, abstractmethod
from dataclasses import replace
from typing import Dict, Optional, Any, cast
from collections.abc import Mapping

from ..consts.core import DEFAULT_MAX_CHARGING_CURRENT, DEFAULT_PEAK_HYSTERESIS
from ..consts.states import ChargingState as _CS
from . import reason_codes as RC
from .watts_per_amp import amps_that_fit, predict_watts
from .peak_guard import pause_cannot_wait, room_for_minimum_s
from .charger_types import (
    assist_gate_open,
    ChargerDecision,
    ChargerIntent,
    ChargerView,
    FleetContext,
    rewrite,
)
from .energy_reclaim import ev_reclaims_battery_charge
from .thin_sun import (
    PACK_FEEDS_CAR_BELOW_BUFFER_W, PACK_FEEDS_CAR_W, PACK_GATE_RUN_EXTRA_W,
    blended_price, no_cheaper_hour_verdict, thin_sun_verdict,
)
from .price_view import (  # (#1372) one place judges a price level
    NOT_CHEAP_LEVELS as _NOT_CHEAP_LEVELS,  # noqa: F401 (#994 test)
    answer_for_level,
    price_blocks_bridge,
)

_LOGGER = logging.getLogger(__name__)


def _cw(watts: float) -> int:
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


def _ev_reclaims(view: ChargerView) -> bool:
    """#576 P2.2 — does this charger reclaim battery-charge power? (Above the
    battery in the one list, SOC ≥ reserve floor, battery not commanded.)
    (#875) Never from a pack whose SOC has not been read.

    (#899 round 2) And never once the METER has disproved it. The car can be
    handed the pack's charging watts by two routes: this position rule, and
    the forecast redirect below. #899 gave the redirect a meter check — three
    cycles of grid import with pack watts in the budget and they stop being
    counted for the rest of the plug-in — and wrote that check into the
    redirect branch only. The position rule is the OTHER branch of the same
    split, and it is the one almost every install takes: a charger seeds at
    priority 3, the pack at 100, so any pack above the reserve floor outranks
    nothing and the car simply gets its watts. On koen71's Huawei the pack
    does not yield them, the meter buys them, and with the credit recorded as
    zero the check could not strike once. The gate belongs here, above the
    split, so no route to the budget can skip it (bug class 29)."""
    f = view.fleet
    if not getattr(f, "battery_soc_known", True):
        return False
    if not getattr(view, "redirect_allowed", True):
        return False
    return ev_reclaims_battery_charge(
        soc=f.battery_soc,
        priority_soc=f.priority_soc,
        ev_priority=view.ev_priority,
        battery_priority=f.battery_priority,
        battery_commanded=f.battery_commanded,
    )


#: (#1403) Every intent names its day state here; a new intent must be
#: added (tests/test_1403_full_power_state.py checks every member).
SOLAR_STATE_BY_INTENT: Dict[ChargerIntent, str] = {
    ChargerIntent.CHARGE_MAX: _CS.SOLAR_FULL_POWER,
    ChargerIntent.CHARGE_AT_AMPS: _CS.SOLAR_CHARGING_ACTIVE,
    ChargerIntent.IDLE: _CS.SOLAR_IDLE,
    ChargerIntent.DISABLE: _CS.SOLAR_IDLE,
    ChargerIntent.RELEASE: _CS.SOLAR_IDLE,
}


#: (#1612) The reasons that say the sun pays for a sized charge. Only these
#: get the "Solar" words on the charger notice; any other sized charge by day
#: (the "no cheaper hour" grid charge, a minimum from grid or battery, a
#: departure floor, a ramp) gets words that name no source.
SUN_PAID_CODES: frozenset[str] = frozenset({RC.CHARGER_SUN,
                                            RC.CHARGER_SUN_BATTERY})


def sun_pays(decision: Any) -> bool:
    """(#1612) Does this decision's own reason say the sun pays for it?"""
    return str(getattr(decision, "reason_code", "") or "") in SUN_PAID_CODES


def solar_state_from_decision(intent: Any, *, soc_ceiling_reached: bool) -> str:
    """The charger's day state, said from what the decision does.

    (#1403) The state names only what the intent carries. ``CHARGE_MAX``
    sends the full current and is blind to where the power comes from, so
    it reads "Charging at full power" — it used to read "Battery assist",
    while the grid often fed it and the battery gave nothing. Real battery
    assist is ``CHARGE_AT_AMPS`` at set amps, the same state as any other
    sized charge.

    #548 — an IDLE caused by the max-SOC ceiling reads "Target reached",
    not a bare "Idle"."""
    if intent is ChargerIntent.IDLE and soc_ceiling_reached:
        return _CS.SOLAR_TARGET_REACHED
    return SOLAR_STATE_BY_INTENT.get(intent, _CS.SOLAR_IDLE)


def solar_charge_display_override(intent: Any, drawing: bool,
                                  no_draw_elapsed_s: float,
                                  grace_s: float = 90.0) -> Optional[str]:
    """Cosmetic per-charger display state for solar charging.

    When SEM commands a charge but the car isn't actually drawing (power
    below the handshake threshold) for longer than ``grace_s``, the
    dashboard should read "ready", not "charging" — otherwise a satisfied /
    full / not-yet-ready car shows a misleading "Charging" while 0 W flows
    (observed live: min_plus_solar offering 9 A to a believed-full car).

    Deliberately **power-based, not SoC-estimate based** — SEM's energy
    estimate drifts (seen reading 100% while the car still drew 4.5 kW), so
    keying the display (let alone the command) off it would mislabel real
    charging. The actuator keeps offering current regardless; this only
    changes the label.

    Returns a ``ChargingState`` string to override with, or ``None`` to keep
    the normal intent-derived state (drawing, or still within ramp-up grace).
    """
    if intent not in (ChargerIntent.CHARGE_AT_AMPS, ChargerIntent.CHARGE_MAX):
        return None
    if drawing:
        return None
    if no_draw_elapsed_s >= grace_s:
        from ..consts.states import ChargingState
        return ChargingState.SOLAR_IDLE
    return None  # within ramp-up grace — a car can take ~30-60 s to start


# ─────────────────────────────────────────────────────────────────
# Helpers — shared zone math (pure, no state)
# ─────────────────────────────────────────────────────────────────

def soc_zone(soc: float, auto_start: float, buffer: float, priority: float) -> int:
    """Map SOC to zone number.

    Pre-architecture this lived as ``SEMCoordinator._raw_zone`` and
    was paired with ``_debounce_zone`` for stateful smoothing. The
    pure ``decide`` doesn't debounce here — that's a coordinator
    concern (the coordinator pre-debounces SOC before building the
    view, or wraps ``decide()`` in a debounce shim).

    Returns 1..4. Higher = more battery available.

    (#870) THE THRESHOLDS ARE SORTED FIRST, and that is load-bearing now
    that the user may place all three anywhere in 5..100. The cascade below
    assumes priority <= buffer <= auto_start, and the old ranges enforced
    that by accident — buffer floored at 50, auto-start at 70 — which is
    also what made coppe218's perfectly reasonable 20/30/50 layout
    impossible to configure.

    Unsorted, the cascade does not merely mis-order the zones, it SKIPS
    one: with auto_start 50 and buffer 80, a 60 % pack answers `60 >= 50`
    and returns Zone 4 — "plenty available" — never reaching the buffer
    test the user set at 80. Sorting makes the boundaries mean what the
    three numbers say regardless of which field holds which, so a mistyped
    zone shifts a boundary instead of deleting one.

    Silently sorting is not the whole answer: a user whose zones are out of
    order has made a mistake and should be told. That is a Repair, raised
    from the coordinator where the config is read — not this function's
    job. This one's job is never to answer nonsense.
    """
    lo, mid, hi = sorted((float(priority), float(buffer), float(auto_start)))
    if soc >= hi:
        return 4
    if soc >= mid:
        return 3
    if soc >= lo:
        return 2
    return 1


def fleet_soc_zone(f: FleetContext) -> int:
    """The fleet's zone this cycle — ``soc_zone`` over the view's SOC.

    (#875) A SOC that has never been read is not 0 %: the reader holds
    0.0 in the field because nothing was measured, and the old code
    read that as Zone 1 for every cycle between a restart and the
    sensor's first report — the car paused on a "battery priority" the
    battery never asked for. An UNKNOWN pack is neither a source nor a
    blocker, so it answers Zone 2: charge the car on surplus, offer no
    battery assist.
    """
    if not getattr(f, "battery_soc_known", True):
        return 2
    return soc_zone(f.battery_soc, f.auto_start_soc, f.buffer_soc, f.priority_soc)


def self_consumption_surplus_w(view: ChargerView, *,
                               allow_reclaim: bool = True) -> float:
    """Pure surplus = solar - home (- battery_charge unless Zone 4)
    (- solar_committed_w by higher-priority chargers).

    Ports ``_self_consumption_strategy`` from
    ``coordinator.py:2787``. Battery charges first below
    ``auto_start_soc``; above it, leftover solar redirects to EV.

    Step 6 multi-charger correctness: ``solar_committed_w`` is
    subtracted so the second charger in the per-charger loop sees
    only the surplus NOT already claimed by charger A. Prevents
    over-allocation of solar in multi-charger fleets.

    (#899 round 2) ``allow_reclaim=False`` asks the same question with the
    #576 position reclaim switched off — the surplus the car would have if
    the pack kept every watt it is charging with. The difference between the
    two answers is what this cycle credited the car FROM the pack, which is
    the number the meter check has to judge (``SolarOnlyMode``). Callers that
    just want the surplus leave it alone.
    """
    f = view.fleet
    # (#1080) granted watts count exactly like measured solar: the
    # closed-meter grant fills the gap up to the car's start power.
    available = (
        f.solar_w + f.curtailment_grant_w - f.home_w - f.solar_committed_w
    )
    # #576 P2.2 — the EV reclaims battery-charge power (charges BEFORE the
    # battery) iff it sits above the battery in the one priority list AND SOC
    # ≥ the reserve floor AND the battery isn't under a command. Otherwise the
    # battery keeps its charge (subtract it). Replaces the old fixed
    # ``auto_start_soc`` (90 %) gate with the position rule the loads use.
    if not (allow_reclaim and _ev_reclaims(view)):
        available -= f.battery_charge_w
    return max(0.0, available)


def reclaimed_pack_w(view: ChargerView) -> float:
    """(#899 round 2) Watts of the pack's own charge this cycle's bare
    surplus handed to the car — the #576 position reclaim, measured rather
    than assumed. Exactly what the surplus gained by not subtracting the
    pack's charge power, so it is right whatever else is in the sum.

    The decision carries it beside the forecast redirect, because both are
    the same watts on the same bet: the pack will take less because the car
    is taking more. The meter is what settles that bet, and it can only
    settle a number it is given."""
    return max(0.0, self_consumption_surplus_w(view)
               - self_consumption_surplus_w(view, allow_reclaim=False))


def _boost_floor_for(view: ChargerView) -> Optional[float]:
    """(#1025) The running battery boost's floor when the boost is for THIS
    charger and the pack's SOC has been read, else None."""
    f = view.fleet
    boosted = getattr(f, "boost_charger_id", None)
    floor = getattr(f, "boost_floor_soc", None)
    if boosted is None or floor is None:
        return None
    if boosted != getattr(getattr(view, "power", None), "charger_id", None):
        return None
    if not getattr(f, "battery_soc_known", True):
        return None
    return float(floor)


def _battery_assist_split(view: ChargerView) -> tuple[float, float]:
    """(#885) The Zone 3/4 budget, kept SPLIT into its two parts:
    ``(surplus, assist)`` — what the sun is giving and what the pack is.

    ``battery_assist_budget_w`` below sums them and is what callers that
    only want the total keep using. The split exists so the battery share
    can be STAMPED on the decision (``assist_w``) rather than re-derived
    downstream from the commitment — one computation, two readers, no
    drift (#282).

    Reached from ``MinPlusSolarMode._decide_day()`` (the Zone 3/4 path),
    directly for the split and via ``battery_assist_budget_w`` for the
    total — ``solar_plus_cheap`` delegates its day path to ``solar_only``
    and ``always_max`` ignores any budget. When the
    home battery is high enough (Zone 3 or 4), it can discharge to
    bridge the gap between solar surplus and EV demand.

    The assist component is the shared SOC-based POTENTIAL
    (``flow_calculator.battery_assist_potential_w``) — capped by the
    user's ``battery_assist_max_power`` and zeroed below the buffer SOC.

    #545 / "max out till self-consumption": in the assist band (Zone 3/4,
    SOC >= buffer, surplus past the solar gate) the FULL potential is
    offered — the inverter discharges the battery into the car down to the
    buffer (the self-consumption reserve floor). The potential ramps with
    SOC (full at auto_start, 0.5x at buffer, 0 below), so the discharge
    self-tapers toward the floor and never crosses it. This supersedes the
    #501 "top up to EV minimum only" cap, which left a full battery idle
    while the EV grid-charged (the #545 chicken-and-egg).

    The pre-#501 formula added ``f.battery_discharge_w`` (the
    battery's TOTAL measured discharge, house share included), which
    ignored the config caps and ratcheted the commanded current
    upward on every home-load spike: more home draw → more discharge
    → bigger "EV budget" → higher amps → more discharge. Using
    potential instead of measurement also preserves the #439 fix —
    no chicken-and-egg gate on currently-flowing discharge.

      Zone 1/2: no battery assist. Return surplus only.
    """
    from .flow_calculator import battery_assist_potential_w

    f = view.fleet
    surplus = self_consumption_surplus_w(view)

    # (#778) The permission gate. Previously the ONLY way to say "the house may
    # use my battery, the car may not" was to set the surplus threshold below
    # absurdly high — a tuning knob doing a permission's job. Unset resolves to
    # ON, so nothing changes for anyone who has not asked.
    if not getattr(f, "battery_may_assist_ev", True):
        return surplus, 0.0

    # (#1025) A battery boost for THIS charger — the user's one-off "into
    # the car down to N %". It has its own floor, so the buffer's zone does
    # not apply; an unread SOC still offers nothing.
    boost_floor = _boost_floor_for(view)
    zone = fleet_soc_zone(f)
    if zone < 3 and boost_floor is None:
        return surplus, 0.0
    # Solar gate: assist only SUPPLEMENTS real solar. Below the
    # configured surplus threshold (default 1200 W) the battery is
    # off-limits to the EV — a sunless evening/overnight session must
    # never drain the home battery into the car. Falls back to surplus
    # only (the day path then behaves like solar_only → idle).
    #
    # (#778 phase 5) …unless the forecast says tonight's spend comes back.
    # This is the case the maintainer's own PROD night exposed: the pack rode
    # 53% into a morning whose forecast refilled it anyway, because the ONLY
    # question anyone asked was "is the sun shining right now". The budget
    # answers a different one — "will tomorrow put this back" — and it is
    # measured, floored and permissioned before it gets here. Master switch
    # OFF by default: this is the first non-inert behaviour in the arc.
    #
    # (03.09: "why do I have to switch it on since I chose the option
    # on the EV charger") The CONSENT is the charger's mode: *Solar + battery*
    # already says the pack may feed this car. The master switch was the
    # release train's inertness device for the arc, not a user concept; it
    # keeps one job — selling forecast surplus to the grid, where no device
    # mode carries the consent. The budget (spendable > 0, tonight's floor)
    # stays the SAFETY either way.
    if not assist_gate_open(surplus, f.battery_assist_min_surplus_w):
        # (#892) a morning window the user opened is consent AND budget: the
        # pack is spent into the car on purpose, bounded by the drain floor
        # decide_battery enforces — so the solar gate does not apply.
        _window = (bool(getattr(f, "ev_morning_window_open", False))
                   or boost_floor is not None)
        _consent = (getattr(view, "mode", None) == "solar_plus_battery"
                    or bool(getattr(f, "forecast_spending_enabled", False))
                    or _window)
        _budget_ok = (float(getattr(f, "battery_spendable_kwh", 0.0) or 0.0) > 0.0
                      or _window)
        if not (_consent and _budget_ok):
            return surplus, 0.0
    potential = battery_assist_potential_w(
        f.battery_soc,
        # (#1025) a boost draws the pack to ITS floor — the user's explicit
        # one-off, below the buffer if they said so.
        f.buffer_soc if boost_floor is None else boost_floor,
        f.auto_start_soc,
        f.battery_assist_max_power_w,
        # (#878) The budget was the KEY — "may the car have any of the pack?"
        # This is the CEILING: how deep it may go before the house stops
        # being covered overnight. The sell sink has taken the same floor
        # since #778; this one was still stopping at the static buffer, so
        # the two sinks disagreed about the same pack.
        dynamic_floor_soc=(getattr(f, "dynamic_floor_pct", None)
                           if boost_floor is None else None),
    )
    # (#878) ONE battery, one allowance. The potential above is derived from
    # fleet-wide values — SOC, buffer, floor, cap — so every charger computes
    # the SAME number. Without subtracting what seniors already claimed, each
    # one added it again: two chargers asked a 5000 W pack for 7727 W, and a
    # floor meant to keep the house covered was drained through at twice the
    # rate its taper assumes. Same cascade as solar_committed_w (#665) and
    # peak_committed_w (#874).
    potential = max(0.0, potential - max(
        0.0, float(getattr(f, "assist_committed_w", 0.0) or 0.0)))
    # #545 / "max out till self-consumption" (user 2026-06-26): once past
    # the solar gate and in the assist band (Zone 3/4, SOC >= buffer),
    # OFFER THE FULL assist potential — let the inverter discharge the
    # battery into the car all the way down to the buffer (the
    # self-consumption reserve floor), not just enough to reach the EV
    # minimum. This raises the offered amps so the car draws more and the
    # otherwise-idle/exporting battery empties into the car, avoiding a
    # grid night-charge (#545 chicken-and-egg, observed live: a full
    # battery sat idle while the EV grid-charged). The potential
    # self-tapers as SOC falls toward the buffer (the ramp in
    # battery_assist_potential_w) and zeroes below it (zone < 3 returns
    # surplus above), so the battery is never drained past the
    # self-consumption floor. Solar-gated (real surplus required); pure
    # amps — SEM issues no battery command, the actuator clamps to the
    # charger max. Supersedes the #501 "top up to EV minimum only" cap.
    # Confirmed live 2026-06-26 that the car follows a higher offer
    # (Zoe: 8A→3.4kW vs 10A→5.3kW).
    return surplus, potential


def battery_assist_budget_w(view: ChargerView) -> float:
    """Total Zone 3/4 budget — solar surplus plus the battery assist.

    Thin sum over :func:`_battery_assist_split`; see that function for
    the gates, the #545 full-potential rationale and the #878 floor.

    Production reads the SPLIT (it needs the battery share separately, to
    stamp ``ChargerDecision.assist_w``); this total-only form is what the
    test suite and the docs refer to. It carries no logic of its own, so it
    cannot drift from the split — and
    ``test_the_split_sums_to_the_public_budget`` pins that identity so a
    future edit cannot make it.
    """
    surplus, assist = _battery_assist_split(view)
    return surplus + assist


def _relabel(decision: ChargerDecision, mode: str, prefix: str) -> ChargerDecision:
    """Re-stamp a decision delegated to another mode's strategy.

    Modes that fall back to another strategy's ``decide()`` must
    not leak the inner mode/reason verbatim: RienduPre's #461 dump
    showed ``charging_strategy: "solar_only: …"`` on a charger
    configured ``solar_plus_cheap``, reading like the configured
    mode was ignored. The relabel keeps the inner detail but names
    the configured mode and why it delegated.
    """
    # (#1174) a new label, not a new decision: the inner why stands
    return cast("ChargerDecision", rewrite(
        decision, mode=mode, reason=f"{prefix} — {decision.reason}",
        reason_code=decision.reason_code,
    ))


#: The ladder walk's ceiling before the actuator's own clamp — no charger
#: SEM supports offers more.
_LADDER_TOP = 80


def amps_from_watts(watts: float, phases: int, voltage: int, table: Mapping[int, float] | None = None) -> int:
    """Watts → whole amps (round down). The actuator (Step 4)
    clamps to ``[min_current_a, max_current_a]``.

    (#846) With a measured ``{amps: W/A}`` table the answer is the largest
    setpoint whose MEASURED draw fits — on the PROD Zoe 5.5 kW buys 10 A,
    not the 7 the nameplate arithmetic hands out. Without one this is the
    nameplate ``watts // (phases × voltage)`` it always was."""
    denom = max(1, phases * voltage)
    if not table:
        return int(watts // denom)
    return amps_that_fit(table, watts, float(denom), max_amps=_LADDER_TOP)


def effective_min_amps(cfg: Any, fallback: int = 6) -> int:
    """Effective per-charger minimum current.

    Combines two SEM-side floors via three-way max (ADR 0010 pattern 3,
    #440):
      * ``ev_min_current`` — the user's chosen SEM-side floor (the
        per-charger minimum).
      * ``vehicle_min_current`` — per-vehicle handshake floor (e.g. a
        Renault Zoe needs ~9 A; if the user records that here, SEM
        won't offer 6 A and watch the contactor sit unused).
    The third leg of the max — the EVSE hardware minimum — is enforced
    in the adapter, not at the decide layer, so it doesn't appear here.

    Safety: the returned floor is also clamped to ``ev_max_current`` to
    prevent a misconfigured ``vehicle_min_current`` (e.g. 20 A on a 16 A
    circuit because the slider's max wasn't lowered) from pinning the
    commanded current above the circuit breaker via the downstream
    ``max(min, min(max, surplus))`` clamp. Reviewer-flagged 2026-06-06.

    Returns:
        ``min(ev_max_current, max(loadpoint_min, vehicle_min or 0))`` as int.
    """
    # (#750) present-as-None is the classic config trap (the or-chain
    # precedent): a key that exists with value None must fall back, not
    # crash the decide layer with a TypeError.
    if isinstance(cfg, dict):
        _raw_min = cfg.get("ev_min_current", fallback)
        try:
            loadpoint_min = (int(_raw_min)
                             if _raw_min not in (None, "") else fallback)
        except (TypeError, ValueError):
            loadpoint_min = fallback
    else:
        loadpoint_min = fallback
    effective = loadpoint_min
    if isinstance(cfg, dict):
        v = cfg.get("vehicle_min_current")
        if v is not None and v != "":
            try:
                effective = max(loadpoint_min, int(v))
            except (TypeError, ValueError):
                pass
        # Defensive clamp: never let the floor exceed the user-set
        # circuit max. If misconfigured the surplus_amps clamp would
        # otherwise pin commanded current at max.
        max_amps_raw = cfg.get("ev_max_current")
        if max_amps_raw is not None:
            try:
                effective = min(effective, int(max_amps_raw))
            except (TypeError, ValueError):
                pass
    return effective


# Tariff levels where holding minimum current to bridge a deficit would
# import EXPENSIVE grid — exactly what min_plus_solar / solar_plus_cheap
# exist to avoid (#524). ``cheap`` / ``very_cheap`` and unknown/static
# (tariff_level None) are bridgeable. Canonical here (decide owns tariff
# classification); charge_stability reads the resulting ``bridgeable`` flag.
# (#1372) the not-cheap level set lives in price_view; _NOT_CHEAP_LEVELS
# stays importable here for the #994 test.


def _idle_bridgeable(view: ChargerView) -> tuple[bool, str]:
    """Classify an IDLE decision: TRANSIENT dip (worth holding the contactor
    through to avoid flapping the car) vs STRUCTURAL stop (the stability
    bridge must NOT hold it — holding would import grid).

    Single source of truth (#461): the SoC / surplus / solar / tariff data
    all live here, so ``decide`` makes the call once and stamps it on the
    decision. ``charge_stability`` then reads ``decision.bridgeable`` instead
    of re-deriving the same truth — honouring the ChargerDecision contract
    ('all fields computed once in decide, no re-derivation downstream').

    Returns ``(bridgeable, why)``. ``why`` is empty when bridgeable; when
    structural it names the cause for the strategy-sensor reason (preserving
    the diagnostics that the bridge used to emit).

    STRUCTURAL (returns False) when ANY of:
      * the sun is effectively gone (``solar_w < min_solar_w``) — deep
        darkness, nothing to bridge to (#461 part 2);
      * a not-cheap tariff window (#524) — holding imports expensive grid;
      * the battery can't assist — below buffer, never read (#875), or not
        permitted to (#778/#885); ``_assist_blocked_why`` owns which — AND
        the real EV surplus (solar − home − reserved battery) can't sustain
        even the minimum charge, so the hold imports grid (PROD 2026-06-27).
    Otherwise TRANSIENT (real surplus or battery assist, cheap/unknown
    tariff) → the full bridge is worth it.
    """
    f = view.fleet
    if float(f.solar_w) < float(f.min_solar_w):
        # (#992, class 99) "sun gone" was a claim about the sky, and the
        # reader's own dashboard refuted it: @alexmc1510 saw this at 828 W
        # of production while the house EXPORTED 316 W (#967). The gate is
        # a configured minimum, not darkness — and it is the same knob
        # SolarOnlyMode quotes correctly a few hundred lines below.
        return False, (
            f"below the solar minimum (solar {_cw(f.solar_w)}W < "
            f"{_cw(f.min_solar_w)}W)"
        )
    # (#893) The tariff clause is scoped to the modes that PRICE their
    # grid use. It used to apply to EVERY mode, which made each daytime
    # solar dip STRUCTURAL whenever electricity was not cheap — i.e. for
    # most tariffs, most of the day: a passing cloud hard-stopped a
    # solar_only session instead of bridging, and the charger cycled with
    # the weather ("switches rapidly because of clouds", DigitalOptics,
    # Fronius + number-entity charger). A bridge in a solar mode is funded
    # by remaining surplus and the battery above its buffer — the user's
    # own stored energy, priced by nobody. The case #524 actually meant —
    # a hold that would knowingly import grid — is exactly what the
    # funding clause below already catches, now also when the battery is
    # forbidden from assisting rather than merely below its buffer.
    from ..consts.ev_charge_modes import MODE_USES_TARIFF
    if (view.mode in MODE_USES_TARIFF
            and price_blocks_bridge(f.tariff_level)):
        return False, f"not-cheap tariff ({f.tariff_level})"
    cfg = view.config if isinstance(view.config, dict) else {}
    min_amps = effective_min_amps(cfg, 6)
    phases = int(cfg.get("ev_phases", 3))
    voltage = int(cfg.get("ev_voltage", 230))
    min_charge_w = int(predict_watts(view.wpa_table, min_amps,
                                     max(1, phases) * max(1, voltage)))
    real_surplus_w = self_consumption_surplus_w(view)
    # (#983) WHICH of the three reasons the pack is off the table — named,
    # not assumed. This gate grew a disjunct in #875 (never read) and another
    # in #893 (the owner's own permission), but the sentence kept quoting the
    # SOC comparison it was written for. RienduPre's install (#983) then read
    # "no battery assist (SoC 98% < buffer 70%)" off a pack sitting at 98 %
    # against a 70 % buffer: a line its own state refutes, naming a cause
    # nobody checked, and hiding the switch the reader actually has to flip.
    # Order = usefulness: an unread SOC makes the comparison meaningless, and
    # a permission holds whatever the SOC says.
    battery_assist_blocked = _assist_blocked_why(f)
    if battery_assist_blocked and real_surplus_w < min_charge_w:
        return False, (
            f"no battery assist ({battery_assist_blocked}) + EV surplus "
            f"{_cw(real_surplus_w)}W < min charge {_cw(min_charge_w)}W"
        )
    return True, ""


def _assist_blocked_why(f: FleetContext) -> str:
    """(#983) Why the home battery may not assist the EV this cycle — the
    disjunct that actually fired, or ``""`` when it may.

    One resolver, so the boolean and the sentence can never disagree: the
    caller's gate IS this function being non-empty. A further reason adds a
    branch here and reaches every reader at once.

    KNOWN GAP, deliberately not closed here (#983 review, needs a decision): #878 gave
    ``battery_assist_potential_w`` an effective floor of
    ``max(buffer_soc, dynamic_floor_pct)``, so a pack at 75 % with a 70 %
    buffer and an 80 % overnight floor delivers ZERO assist while this resolver
    — like the ``or``-chain it replaced — still answers "it may assist", and
    ``_idle_bridgeable`` holds the contactor on grid watts. Adding that arm
    changes CONTROL (transient idles become structural), which is a different
    change from #983's; it is pre-existing on both sides of this fix.
    """
    if not getattr(f, "battery_soc_known", True):        # (#875) never read
        return "battery SoC never read"
    if not getattr(f, "battery_may_assist_ev", True):    # (#778/#885) consent
        return "battery is not allowed to assist the EV (your setting)"
    if float(f.battery_soc) < float(f.buffer_soc):
        return f"SoC {f.soc_label} < buffer {f.buffer_soc:.0f}%"
    return ""


# ─────────────────────────────────────────────────────────────────
# Mode strategy protocol
# ─────────────────────────────────────────────────────────────────

class ModeStrategy(ABC):
    """One ``decide`` implementation per charge mode.

    Subclasses are pure: no ``self`` state, no instance attributes.
    Instantiated once at module import time, called by ``decide()``
    for every (charger, cycle) tuple.
    """

    @abstractmethod
    def decide(self, view: ChargerView) -> ChargerDecision:
        """Compute the per-cycle decision for this mode."""


# ─────────────────────────────────────────────────────────────────
# off — explicit user disable
# ─────────────────────────────────────────────────────────────────

class OffMode(ModeStrategy):
    """(#898) Hands-off. The User Guide has said since 1.7 that Off means
    *SEM continues monitoring but does not send any commands to the
    charger* — the code produced DISABLE and the reconciler re-asserted it
    on every rogue start, stopping a session the user began elsewhere.
    RELEASE issues nothing; the reconciler ends SEM's own running session
    once on the way in (see ``DesiredState.RELEASED``)."""

    def decide(self, view: ChargerView) -> ChargerDecision:
        return ChargerDecision(
            charger_id=view.power.charger_id,
            mode="off",
            intent=ChargerIntent.RELEASE,
            commanded_amps=0,
            budget_w=0.0,
            reason="off mode — hands-off, SEM sends nothing to this charger (#898)",
            reason_code=RC.CHARGER_OFF,
        )


# ─────────────────────────────────────────────────────────────────
# always_max — full power regardless of source
# ─────────────────────────────────────────────────────────────────

class AlwaysMaxMode(ModeStrategy):
    """Charge at hardware max. Grid backfill expected."""

    def decide(self, view: ChargerView) -> ChargerDecision:
        # (#1153) Every mode idles on a car that is ABSENT, not on one that
        # is merely not known: a charger with no plug sensor shows a car
        # only while it draws, so "disconnected" there would never start it
        # again. The offers it gets are bounded by ChargeStability.
        if view.power.car_absent:
            return ChargerDecision(
                charger_id=view.power.charger_id,
                mode="always_max",
                intent=ChargerIntent.IDLE,
                # CAUSE: car_absent above — the plug answers "no car" (#1471)
                reason="always_max: no car plugged in",
                reason_code=RC.CHARGER_NO_CAR,
            )
        cfg = view.config if isinstance(view.config, dict) else {}
        asked = cfg.get("hardware_limited_from_a")
        # (#1376) A charger that caps its own current says so, instead of
        # looking like SEM holds it back.
        limit = (f" — the charger's own limit is {cfg.get('ev_max_current')} A"
                 f" (SEM allows {asked} A); check the charger's own setting"
                 if asked else "")
        return ChargerDecision(
            charger_id=view.power.charger_id,
            mode="always_max",
            intent=ChargerIntent.CHARGE_MAX,
            commanded_amps=0,  # adapter resolves from device.max_current
            budget_w=0.0,  # not budget-limited
            reason="always_max mode — charge at hardware maximum" + limit,
            reason_code=RC.CHARGER_MAX,
        )


# ─────────────────────────────────────────────────────────────────
# solar_only — strict surplus, never grid import
# ─────────────────────────────────────────────────────────────────

class SolarOnlyMode(ModeStrategy):
    """Charge only from solar surplus. Never imports grid for EV.

    Below ``min_power_threshold`` (the charger's
    ``min_current_a * phases * voltage``), the actuator must idle
    rather than command sub-min amps — KEBA would reject and
    self-charge (#353). Decision returns ``IDLE`` with
    ``budget_w`` set so the dashboard shows the available surplus.
    """

    MIN_AMPS_FALLBACK = 6
    PHASES_FALLBACK = 3
    VOLTAGE_FALLBACK = 230

    def decide(self, view: ChargerView) -> ChargerDecision:
        f = view.fleet
        cid = view.power.charger_id

        if view.power.car_absent:
            return ChargerDecision(
                charger_id=cid, mode="solar_only",
                intent=ChargerIntent.IDLE,
                # CAUSE: car_absent above — the plug answers "no car" (#1471)
                reason="solar_only: no car plugged in",
                reason_code=RC.CHARGER_NO_CAR,
            )

        # (#634) The "At least" floor is a mode-independent GUARANTEE: at
        # night, when the day's solar under-delivered the floor, top up the
        # DIFFERENCE from grid (the shared night decision — deadline-sized,
        # peak-managed #630). Floor 0 keeps the classic behaviour below:
        # solar_only never grids at night (#346).
        if f.is_night and view.target_kwh is not None and view.target_kwh > 0.1:
            return night_top_up_decision(view, "solar_only")

        # No meaningful solar → idle. At night this fires immediately
        # (solar=0) producing the #346-correct behaviour: solar_only
        # at night never imports grid.
        if f.solar_w < f.min_solar_w:
            return ChargerDecision(
                charger_id=cid, mode="solar_only",
                intent=ChargerIntent.IDLE,
                reason=(
                    f"solar_only: solar={_cw(f.solar_w)}W < "
                    f"{_cw(f.min_solar_w)}W threshold"
                ),
                reason_code=RC.CHARGER_LOW_SUN,
            )

        # Compute surplus available to EV. Bare surplus subtracts
        # battery_charge_w when SOC < auto_start_soc — the battery
        # has priority on solar in that band.
        bare_surplus_w = self_consumption_surplus_w(view)
        # (#899 round 2) …and when it does NOT subtract it, these are the
        # pack's watts, sitting inside "bare" where the meter check could
        # not see them. Measured here, added to the redirect below, and
        # carried on the decision as one number the meter can judge.
        pack_reclaim_w = reclaimed_pack_w(view)

        # Forecast-aware battery_charge redirect. The v1.6.x
        # ``calculate_canonical_ev_budget(SOLAR_ONLY)`` branch added
        # this on top of bare surplus; ported here so the strategy
        # decision sees the same effective budget the canonical
        # method will compute. Without the parity, a viable
        # SOLAR_ONLY cycle (high forecast, modest surplus) collapses
        # to IDLE before the canonical SOLAR_ONLY math gets a chance
        # to run — the regression
        # ``tests/scenarios/2026-05-29_budget_unify_redirect.yaml``
        # pins.
        # #576 P2.2 — avoid the double-count: when the position rule already
        # reclaims the battery charge (bare_surplus stops subtracting it), the
        # forecast redirect must NOT add it a second time. The redirect stays
        # only as the fallback for when the EV does NOT reclaim by position
        # (below the battery, or below the reserve floor) — its original role.
        # (#899) Two more reasons to credit nothing: a COMMANDED pack keeps
        # its watts (parity with ``reclaimable_battery_w`` — a forced or
        # scheduled charge is honoured, not sold to the car), and a session
        # whose redirect the METER already contradicted (sustained import
        # with a redirect in the budget: the pack did not yield) is vetoed
        # until the next plug-in — ``view.redirect_allowed``.
        # (#899 round 2) …and a THIRD: a pack whose SOC has not been read.
        # #875 put that rule in ``_ev_reclaims``, and an unread SOC there
        # returns False — which sent the cycle down this branch instead,
        # where ``battery_redirect_w`` was handed the reader's 0.0 fallback
        # and credited 1350 W of an unread pack. The guard that denies one
        # door has to deny the other, or it just moves the traffic.
        from .flow_calculator import battery_redirect_w as _redirect
        redirect_w = 0.0 if (
            _ev_reclaims(view)
            or not getattr(view, "redirect_allowed", True)
            or not getattr(f, "battery_soc_known", True)
        ) else _redirect(
            f.battery_charge_w, f.battery_soc,
            f.battery_capacity_kwh, f.forecast_remaining_kwh,
            battery_commanded=bool(getattr(f, "battery_commanded", False)),
        )
        surplus_w = bare_surplus_w + redirect_w

        # The actuator/adapter knows the real min — for the decide
        # we use a sensible fallback (6 A × 3 × 230 V = 4140 W) so
        # the decision is correct even without the adapter wired in.
        # Step 4 will route min through the adapter.
        cfg = view.config
        min_amps = effective_min_amps(cfg, self.MIN_AMPS_FALLBACK)
        phases = int(cfg.get("ev_phases", self.PHASES_FALLBACK)) \
            if isinstance(cfg, dict) else self.PHASES_FALLBACK
        voltage = int(cfg.get("ev_voltage", self.VOLTAGE_FALLBACK)) \
            if isinstance(cfg, dict) else self.VOLTAGE_FALLBACK
        min_w = int(predict_watts(view.wpa_table, min_amps, phases * voltage))

        # (#899 round 2) Say it, wherever the answer lands — both returns
        # below. A budget that just lost the pack's watts needs a sentence,
        # or the reader sees a 3800 W sun and a car that stopped, or dropped
        # 10 A, for no stated reason.
        _vetoed = "" if getattr(view, "redirect_allowed", True) else (
            " [battery kept its charge — the grid paid, so SEM stopped "
            "counting it]"
        )
        # …and name the pack watts that ARE in the budget. Round 1 printed
        # "redirect=0W" over a budget carrying 2700 W of the pack, which is
        # the line that made this look closed for ten months. Silent when
        # there are none, so the common case reads exactly as before.
        _pack_term = f" + battery={_cw(pack_reclaim_w)}W" if pack_reclaim_w else ""

        if surplus_w < min_w:
            return ChargerDecision(
                charger_id=cid, mode="solar_only",
                intent=ChargerIntent.IDLE,
                budget_w=surplus_w,
                reason=(
                    f"solar_only: surplus={_cw(surplus_w)}W "
                    f"(bare={_cw(bare_surplus_w)}W + redirect={_cw(redirect_w)}W"
                    f"{_pack_term}) "
                    f"< min={min_w}W (={min_amps}A) — idle{_vetoed}"
                ),
                reason_code=RC.CHARGER_LOW_SUN,
            )

        max_amps = int(cfg.get("ev_max_current", DEFAULT_MAX_CHARGING_CURRENT)) \
            if isinstance(cfg, dict) else DEFAULT_MAX_CHARGING_CURRENT
        amps = max(min_amps, min(max_amps, amps_from_watts(surplus_w, phases, voltage, view.wpa_table)))
        return ChargerDecision(
            charger_id=cid, mode="solar_only",
            intent=ChargerIntent.CHARGE_AT_AMPS,
            commanded_amps=amps, budget_w=surplus_w,
            # (#899) checked against the meter — BOTH doors, or the check
            # is blind on the one nearly every install uses.
            redirect_w=float(redirect_w + pack_reclaim_w),
            reason=(
                f"solar_only: surplus={_cw(surplus_w)}W "
                f"(bare={_cw(bare_surplus_w)}W + redirect={_cw(redirect_w)}W"
                f"{_pack_term}) "
                f"→ {amps}A (solar={_cw(f.solar_w)}W, home={_cw(f.home_w)}W, "
                f"batt_chg={_cw(f.battery_charge_w)}W){_vetoed}"
            ),
            reason_code=RC.CHARGER_SUN,
        )


# ─────────────────────────────────────────────────────────────────
# min_plus_solar — solar surplus + Min floor at night
# ─────────────────────────────────────────────────────────────────

def night_top_up_decision(view: "ChargerView", mode_name: str,
                          phase: str = "night") -> "ChargerDecision":
    """(#634) The shared overnight floor top-up decision — the "At least"
    guarantee. The MODE is the daytime axis; ANY night-capable mode delegates
    here (min_plus_solar always; solar_only when its floor > 0). Overnight
    source is GRID by design — never the home battery (#634 standing rule);
    internally this is the #620 three-source axis with the source
    auto-derived (floor>0 ⇒ grid, floor=0 ⇒ off), no GUI surface.
    Inherits the #630 peak-managed top-up rate and the deadline sizing.

    ``phase`` only labels the reason. (#856) The cheapest-hours mode calls
    this by DAY too — a cheap daytime hour tops the Min floor up exactly as
    the night window does — so "night:" in a daytime reason would be a lie
    on the strategy sensor."""
    cid = view.power.charger_id

    # Already at Min — idle.
    if view.target_kwh is not None and view.target_kwh <= 0.1:
        return ChargerDecision(
            charger_id=cid, mode=mode_name,
            intent=ChargerIntent.IDLE,
            reason=(
                f"{mode_name} {phase}: target reached "
                f"(remaining={view.target_kwh:.2f} kWh)"
            ),
            reason_code=RC.CHARGER_MIN_DONE,
        )

    # (#638) The planning layer placed this charge in a later window.
    #
    # Sits BELOW target-reached, so a charge that simply finished is never
    # reported as waiting — and ABOVE every charge branch below, because
    # this function is the ONE seam all three night-capable modes funnel
    # through (``solar_only`` and ``min_plus_solar`` call it directly,
    # ``solar_plus_cheap`` via ``_decide_night``). Putting the check here
    # rather than in each mode is the whole point: the 2026-06-02 fix
    # repaired ``solar_plus_cheap`` alone and left the class standing in
    # its two siblings, which is how PROD came to finish a charge on
    # 2026-08-06 half an hour before its own planned window opened.
    #
    # Safe to obey unconditionally: ``energy_plan_actuation.ev_overlay``
    # only raises ``hold`` after PROVING the remaining blocks can still
    # deliver what is owed, and stands down entirely for a forcing
    # deadline or an unreachable floor. (#1415) The one forcing deadline it
    # may hold is the departure floor after the night end, and only while
    # the even floor could still land from the next block's start at the
    # car's measured draw. A hold is never a mere preference.
    if view.plan.hold:
        detail = f" — {view.plan.reason}" if view.plan.reason else ""
        if view.plan.until is not None:
            detail += f" (until {view.plan.until:%H:%M})"
        return ChargerDecision(
            charger_id=cid, mode=mode_name,
            intent=ChargerIntent.IDLE,
            reason=f"{mode_name} {phase}: waiting for the planned window{detail}",
            reason_code=(RC.CHARGER_PLAN_WAIT_UNTIL if view.plan.until is not None
                         else RC.CHARGER_PLAN_WAIT),
            reason_params=({"time": f"{view.plan.until:%H:%M}"}
                           if view.plan.until is not None else {}),
        )

    cfg = view.config if isinstance(view.config, dict) else {}
    min_amps = effective_min_amps(cfg, 6)
    max_amps = int(cfg.get("ev_max_current", DEFAULT_MAX_CHARGING_CURRENT))

    # Deadline override (#246) — the planner pre-computed the
    # required current and put it on the view. If the deadline
    # is active, use it as the floor.
    if view.deadline_amps > 0:
        # (#630 precedence fix) The deadline gives the REQUIRED floor; the
        # peak-managed top-up rate (#630) may charge FASTER than required —
        # finish early, free the window. Take whichever is higher, clamped.
        # Pre-fix the deadline branch shadowed top_up_amps entirely, so the
        # peak-managed rate never engaged at night (deadline_amps is always
        # >0 once a night window resolves).
        governed = max(view.deadline_amps, view.top_up_amps)
        amps = min(max_amps, max(min_amps, governed))
        tag = " (peak-managed)" if view.top_up_amps > view.deadline_amps else ""
        return ChargerDecision(
            charger_id=cid, mode=mode_name,
            intent=ChargerIntent.CHARGE_AT_AMPS,
            commanded_amps=amps,
            reason=(
                f"{mode_name} {phase}: deadline floor {amps}A{tag}, "
                f"remaining {view.target_kwh:.1f} kWh"
            ),
            reason_code=RC.CHARGER_DEADLINE,
        )

    # Plain night top-up. (#630) Run at the peak-managed headroom rate
    # when the planner computed one — finish early and free the window
    # for lower-priority cheap-hours loads — else the legacy Min floor.
    amps = max(min_amps, min(max_amps, view.top_up_amps)) \
        if view.top_up_amps > 0 else min_amps
    remaining_str = (
        f"{view.target_kwh:.1f}" if view.target_kwh is not None else "?"
    )
    return ChargerDecision(
        charger_id=cid, mode=mode_name,
        intent=ChargerIntent.CHARGE_AT_AMPS,
        commanded_amps=amps,
        reason=(
            f"{mode_name} {phase}: top-up at {amps}A"
            + (" (peak-managed)" if amps != min_amps else "")
            + f", remaining {remaining_str} kWh"
        ),
        reason_code=RC.CHARGER_TOP_UP,
    )




class MinPlusSolarMode(ModeStrategy):
    """Daytime: zone-aware surplus (same as solar_only when SOC
    high enough). Night: top up to ``target_kwh`` Min floor using
    grid (#245).
    """

    def decide(self, view: ChargerView) -> ChargerDecision:
        f = view.fleet
        cid = view.power.charger_id

        if view.power.car_absent:
            return ChargerDecision(
                charger_id=cid, mode="min_plus_solar",
                intent=ChargerIntent.IDLE,
                # CAUSE: car_absent above — the plug answers "no car" (#1471)
                reason="min_plus_solar: no car plugged in",
                reason_code=RC.CHARGER_NO_CAR,
            )

        if f.is_night:
            return self._decide_night(view)
        # (#1381 D23) Sun + tariff with battery help: the battery-aware sun
        # answer (zones, assist, its own Min floor), then the ONE day rule
        # Sun + tariff has with or without help (``_sun_tariff_day``).
        return _sun_tariff_day(view, "min_plus_solar", self._decide_day(view))

    def _decide_night(self, view: ChargerView,
                      mode_name: str = "min_plus_solar") -> ChargerDecision:
        return night_top_up_decision(view, mode_name)

    def _decide_day(self, view: ChargerView,
                    mode_name: str = "min_plus_solar",
                    allow_min_floor: bool = True) -> ChargerDecision:
        """Daytime Zone-aware battery assist on top of solar surplus.
        Zone 4 (SOC≥90) drains battery to EV; Zone 3 (SOC≥70)
        discharges battery if it's already; Zone 2 is pure solar
        (same as solar_only); Zone 1 idles.

        (#885 matrix) Parameterized so ``solar_plus_battery`` — the
        restored legacy ``pv`` mode: PV + pack, no grid — runs the SAME
        Zone 3/4 body with ``allow_min_floor=False`` instead of carrying
        a hand-copied twin. One implementation, two modes; the #282
        drift class is exactly two copies of this arithmetic."""
        f = view.fleet
        cid = view.power.charger_id
        if view.power.car_absent:
            return ChargerDecision(
                charger_id=cid, mode=mode_name,
                intent=ChargerIntent.IDLE,
                # CAUSE: car_absent above — the plug answers "no car" (#1471)
                reason=f"{mode_name}: no car plugged in",
                reason_code=RC.CHARGER_NO_CAR,
            )
        zone = fleet_soc_zone(f)
        # Zone 1: battery priority — never charge EV from anywhere
        # when battery is below priority_soc.
        if zone == 1:
            # (#983) Name the boundary ``soc_zone`` ACTUALLY used. Since #870
            # the three thresholds are sorted first, so with priority 40 and
            # buffer 30 the Zone-1 edge is 30 — and a reader told to lower
            # "priority=40" would change nothing. The relation stays true
            # either way, which is why only naming the right operand fixes it.
            _edge = min(float(f.priority_soc), float(f.buffer_soc),
                        float(f.auto_start_soc))
            _knob = ("priority" if _edge == float(f.priority_soc)
                     else "lowest zone threshold")
            return ChargerDecision(
                charger_id=cid, mode=mode_name,
                intent=ChargerIntent.IDLE,
                reason=(
                    f"{mode_name} day: Zone 1 "
                    f"(SOC={f.battery_soc:.0f}% < {_knob}="
                    f"{_edge:.0f}%) — battery priority"
                ),
                reason_code=RC.CHARGER_BATTERY_FIRST,
            )
        # Zone 2: pure solar (same as solar_only).
        if zone == 2:
            return _relabel(
                _SOLAR_ONLY.decide(view), mode_name,
                f"{mode_name} day Zone 2 (SOC={f.soc_label})",
            )
        # Zone 3 / 4: surplus + capped SOC-based battery assist (#501).
        # The budget uses the battery's POTENTIAL (never gated on
        # currently-flowing discharge — that was the #439
        # chicken-and-egg) capped at ``battery_assist_max_power``.
        # (#885) Keep the two funders APART. ``budget_w`` is still their
        # sum (every downstream reader is unchanged), but knowing which
        # part the pack is funding lets the decision report its own
        # battery draw instead of the coordinator reconstructing it from
        # fleet totals afterwards.
        surplus_w, assist_avail_w = _battery_assist_split(view)
        budget_w = surplus_w + assist_avail_w
        cfg = view.config if isinstance(view.config, dict) else {}
        min_amps = effective_min_amps(cfg, 6)
        max_amps = int(cfg.get("ev_max_current", DEFAULT_MAX_CHARGING_CURRENT))
        phases = int(cfg.get("ev_phases", 3))
        voltage = int(cfg.get("ev_voltage", 230))
        surplus_amps = amps_from_watts(budget_w, phases, voltage, view.wpa_table)

        def _assist_share(commanded_amps: int) -> float:
            """(#885) Watts of the PACK this commitment actually spends.

            Solar funds first, the battery covers the gap, grid takes the
            rest — so a charger commanded 6 A under a fat budget draws far
            less battery than it was offered. Mirrors
            :func:`solar_commitment_w`'s plain amps x phases x voltage so
            the two fleet accumulators measure commitments the same way.
            """
            commanded_w = float(commanded_amps) * float(phases) * float(voltage)
            return max(0.0, min(assist_avail_w, commanded_w - surplus_w))

        # Need-gated min floor (#501, amends ADR 0010 pattern 1).
        # The mode's Min guarantee lives in the night top-up; the
        # daytime floor (commit-then-measure, grid backfills) engages
        # ONLY when tonight's window can no longer deliver the
        # remaining Min at max current — i.e. when waiting genuinely
        # risks the guarantee. Pre-#501 the floor was unconditional
        # in Zone 3/4: a cloudy afternoon at 70-90% SOC ground the
        # home battery into the EV with sustained grid backfill, and
        # the floor even applied after Min was already met.
        remaining = view.target_kwh
        floor_needed = (
            allow_min_floor
            and remaining is not None
            and remaining > 0.1
            and remaining > view.night_deliverable_kwh
        )
        if floor_needed:
            amps = max(min_amps, min(max_amps, surplus_amps))
            return ChargerDecision(
                charger_id=cid, mode=mode_name,
                intent=ChargerIntent.CHARGE_AT_AMPS,
                commanded_amps=amps, budget_w=budget_w,
                assist_w=_assist_share(amps),
                # (#899 round 2) Deliberately 0, and this is the one branch
                # where that is the truth. The floor BUYS grid on purpose —
                # the Min guarantee outranks the sun here — so import proves
                # nothing about whether the pack yielded, and declaring pack
                # watts would strike on the mode doing its job.
                redirect_w=0.0,
                reason=(
                    f"{mode_name} day Zone {zone}: Min floor engaged "
                    f"({remaining:.1f} kWh remaining > "
                    f"{view.night_deliverable_kwh:.1f} kWh night-deliverable) "
                    f"→ {amps}A (budget={_cw(budget_w)}W, floor={min_amps}A)"
                ),
                reason_code=RC.CHARGER_MIN_TODAY,
            )
        if surplus_amps >= min_amps:
            amps = min(max_amps, surplus_amps)
            return ChargerDecision(
                charger_id=cid, mode=mode_name,
                intent=ChargerIntent.CHARGE_AT_AMPS,
                commanded_amps=amps, budget_w=budget_w,
                assist_w=_assist_share(amps),
                # (#899 round 2) Zone 3/4 reaches the same position reclaim
                # through ``_battery_assist_split``, so it spends the pack's
                # charging watts exactly as ``solar_only`` does and owes the
                # meter the same number. ``assist_w`` stays out of it: a
                # DISCHARGE the user asked for is a different bet, and the
                # meter has nothing to say about it.
                redirect_w=reclaimed_pack_w(view),
                reason=(
                    f"{mode_name} day Zone {zone}: budget={_cw(budget_w)}W "
                    f"→ {amps}A (solar surplus + capped battery assist)"
                ),
                reason_code=RC.CHARGER_SUN_BATTERY,
            )
        remaining_str = f"{remaining:.1f}" if remaining is not None else "?"
        # The idle tail differs per mode: min_plus_solar reassures about the
        # Min guarantee; solar_plus_battery HAS no Min concept, so promising
        # a night window would be a lie about what the mode does.
        tail = (
            f"— Min ({remaining_str} kWh) is covered by the night window, "
            f"staying self-consumption-only"
            if allow_min_floor else
            "— staying idle (this mode spends solar and the pack only)"
        )
        return ChargerDecision(
            charger_id=cid, mode=mode_name,
            intent=ChargerIntent.IDLE,
            # (#1412) what was on offer, for a charger that changes phases:
            # the phase planner reads it to start an idle charger on one
            # phase. Every other charger keeps the 0.0 it always carried.
            budget_w=(budget_w if cfg.get("ev_phase_switching_enabled", False)
                      else 0.0),
            reason=(
                f"{mode_name} day Zone {zone}: budget={_cw(budget_w)}W "
                f"below {min_amps}A min {tail}"
            ),
            reason_code=RC.CHARGER_LOW_SUN,
        )


# ─────────────────────────────────────────────────────────────────
# solar_plus_cheap — solar + cheap-tariff windows at night
# ─────────────────────────────────────────────────────────────────

class SolarPlusBatteryMode(ModeStrategy):
    """PV surplus plus the home battery — and nothing else. (#885 matrix)

    The restored half of the legacy ``pv`` / ``self_consumption`` split
    that the #277 consolidation collapsed: since then the ONLY way to let
    the pack help the car was ``min_plus_solar``, which also commits the
    user to a Min floor and grid backfill. Loads kept the distinction
    (#620: "Solar only" vs "Solar + battery"); this gives chargers the
    same choice back.

    Day: the exact ``min_plus_solar`` Zone 3/4 body with the Min-floor
    branch off — one implementation, see ``_decide_day``.
    Night: ``solar_only``'s contract, verbatim — never grid-charges
    (#346), and the #634 "At least" floor remains the mode-independent
    overnight guarantee (per-charger-explicit, per #679, which gates this
    mode exactly like ``solar_only`` in ``mode_allows_night_charging``).
    """

    def decide(self, view: ChargerView) -> ChargerDecision:
        f = view.fleet
        cid = view.power.charger_id

        if view.power.car_absent:
            return ChargerDecision(
                charger_id=cid, mode="solar_plus_battery",
                intent=ChargerIntent.IDLE,
                # CAUSE: car_absent above — the plug answers "no car" (#1471)
                reason="solar_plus_battery: no car plugged in",
                reason_code=RC.CHARGER_NO_CAR,
            )

        if f.is_night:
            # Same shape as SolarOnlyMode: an explicit "At least" floor is
            # the only thing that may grid at night; without one, idle.
            if view.target_kwh is not None and view.target_kwh > 0.1:
                return night_top_up_decision(view, "solar_plus_battery")
            return ChargerDecision(
                charger_id=cid, mode="solar_plus_battery",
                intent=ChargerIntent.IDLE,
                reason=(
                    "solar_plus_battery night: no At-least floor set — "
                    "this mode never grid-charges (#346 contract, same "
                    "as solar_only)"
                ),
                reason_code=RC.CHARGER_NO_NIGHT,
            )

        return _MIN_PLUS_SOLAR._decide_day(
            view, mode_name="solar_plus_battery", allow_min_floor=False,
        )



def _deadline_floor(view: "ChargerView", mode_name: str,
                    base: "ChargerDecision") -> "Optional[ChargerDecision]":
    """(#1381 D23) The deadline-safety day floor of Sun + tariff: charge at
    the minimum (or more, when the sun already offers more) by day ONLY when
    tonight's window can no longer deliver the remaining "At least" — the
    #501 rule ``min_plus_solar`` always had, now with or without battery
    help. None when it does not apply, or when the base answer already is
    that floor (``min_plus_solar``'s own Zone 3/4 branch) or keeps the car
    out for the battery (Zone 1: the battery fills first — a battery-help
    rule, and the switch governs battery help)."""
    remaining = view.target_kwh
    if (remaining is None or remaining <= 0.1
            or remaining <= view.night_deliverable_kwh):
        return None
    if base.reason_code in (RC.CHARGER_MIN_TODAY, RC.CHARGER_BATTERY_FIRST):
        return None
    if base.intent is ChargerIntent.CHARGE_MAX:
        return None
    cfg = view.config if isinstance(view.config, dict) else {}
    min_amps = effective_min_amps(cfg, 6)
    max_amps = int(cfg.get("ev_max_current", DEFAULT_MAX_CHARGING_CURRENT))
    amps = min_amps
    if base.intent is ChargerIntent.CHARGE_AT_AMPS:
        amps = max(min_amps, int(base.commanded_amps or 0))
    amps = min(max_amps, amps)
    return ChargerDecision(
        charger_id=view.power.charger_id, mode=mode_name,
        intent=ChargerIntent.CHARGE_AT_AMPS,
        commanded_amps=amps, budget_w=base.budget_w,
        redirect_w=0.0,
        reason=(
            f"{mode_name} day: Min floor engaged "
            f"({remaining:.1f} kWh remaining > "
            f"{view.night_deliverable_kwh:.1f} kWh night-deliverable) "
            f"→ {amps}A"
        ),
        reason_code=RC.CHARGER_MIN_TODAY,
    )


def _sun_tariff_day(view: "ChargerView", mode_name: str,
                    base: "ChargerDecision") -> "ChargerDecision":
    """(#1381 D23) THE day rule of Sun + tariff, one copy for both stored
    strategies behind it (help off: ``solar_plus_cheap``, help on:
    ``min_plus_solar``). ``base`` is the mode's own sun answer — sun only,
    or sun with battery help. The battery switch changes ONLY that base;
    everything a tariff adds by day is here, in this order:

    1. the deadline floor (``_deadline_floor``) — the "At least" guarantee
       outranks a dear hour;
    2. a peak (dear) hour starts no grid charge: the sun answer stands;
    3. a cheap hour tops the "At least" up from the grid (#856), the sun
       winning whenever it offers more;
    4. a thin sun hour may take the rest from the grid (#1411);
    5. (#1469) no hour before the deadline is cheaper and the plan booked
       a grid block now → charge at the minimum now, the pack held at the
       house load (help on or off).
    """
    f = view.fleet
    floor = _deadline_floor(view, mode_name, base)
    if floor is not None:
        return floor
    if base.reason_code == RC.CHARGER_MIN_TODAY:
        return base             # the base already is that floor (help on)
    level = answer_for_level(f.tariff_level)
    if level.peak:
        return _relabel(
            base, mode_name,
            f"{mode_name} day: tariff={f.tariff_level} → pausing grid imports")
    if level.is_cheap:
        solar = base
        if view.target_kwh is None or view.target_kwh <= 0.1:
            # Nothing to fill: the cheap hour has no floor to top up.
            # Say which knob would change that — hoyte's install had
            # "At least 0 kWh" and saw a plan that looked wrong.
            if solar.intent is ChargerIntent.IDLE:
                return replace(
                    solar,
                    reason=(f"{solar.reason} — cheap hour unused: no Min "
                            f"target to fill (set 'At least' on the EV card)"),
                )
            return solar
        grid = night_top_up_decision(
            view, mode_name, phase="day (cheap tariff)")
        if (solar.intent is ChargerIntent.CHARGE_AT_AMPS
                and grid.intent is ChargerIntent.CHARGE_AT_AMPS
                and solar.commanded_amps >= grid.commanded_amps):
            return replace(
                solar, reason=f"{solar.reason} (cheap hour: solar offer wins)")
        # (#1415) A plan hold by day (only after the night end, with
        # *Finish by departure*) holds the GRID charge for a later block.
        # It never stops the sun.
        if (view.plan.hold
                and solar.intent is ChargerIntent.CHARGE_AT_AMPS):
            return solar
        return grid
    # (#1469) one owner per session: a charge the "no cheaper hour" step
    # started is not relabelled by the thin-sun top-up (and vice versa,
    # ``no_cheaper_hour_verdict``)
    _t = getattr(view, "thin_sun", None)
    owned = getattr(_t, "session_kind", None) == "no_cheaper"
    thin = None if owned else _thin_sun_top_up(view, base)
    if thin is not None and thin.intent is not ChargerIntent.IDLE:
        return thin
    # (#1469) help on or off. With help on, help's own case (spare sun past
    # its threshold) charges the car first, so the base is not IDLE and this
    # step does not run; below it the step runs and the coordinator brakes
    # the pack to the house load while it drives the car (``_ev_help_allowed``).
    now_charge = _no_cheaper_hour_top_up(view, thin or base)
    if now_charge is not None:
        return now_charge
    return thin or base


#: (#1440) The thin-sun rule's "no" → the sentence the charger shows. Asked
#: only while the plan has a sun + grid block now, or a session of the rule
#: was running: then the user sees the block and needs the rule's own cause.
#: Until #1440 every "no" left the sun-only reason ("not enough spare sun"),
#: so a booked block with an idle car said nothing about the battery, the
#: price or the peak limit that held it.
THIN_SUN_HELD_CODES: Dict[str, str] = {
    "battery_takes_sun": RC.CHARGER_THIN_SUN_BATTERY,
    "battery_would_pay": RC.CHARGER_THIN_SUN_BATTERY_PAYS,
    "battery_pays": RC.CHARGER_THIN_SUN_BATTERY_PAYS,
    "not_cheaper": RC.CHARGER_THIN_SUN_LATER,
    "never_pays": RC.CHARGER_THIN_SUN_LATER,
    "forecast_covers": RC.CHARGER_THIN_SUN_SUN_LATER,
    "no_grid_room": RC.CHARGER_THIN_SUN_PEAK,
    "peak_limit": RC.CHARGER_THIN_SUN_PEAK,
    "export_unknown": RC.CHARGER_THIN_SUN_UNKNOWN,
    "forecast_unknown": RC.CHARGER_THIN_SUN_UNKNOWN,
    "price_unknown": RC.CHARGER_THIN_SUN_UNKNOWN,
    "price_unread": RC.CHARGER_THIN_SUN_UNKNOWN,
}
#: (#1440) The "no"s that keep the sun-only reason and code: the reason
#: already is the cause (too little sun) — the reason text names the word.
THIN_SUN_KEEPS_CODE = frozenset({"no_sun", "sun_gone"})
#: (#1440) The "no"s where the rule was not the one deciding: no block,
#: nothing to buy, no inputs, or enough sun for the sun alone.
THIN_SUN_NOT_ASKED = frozenset({
    "not_evaluated", "no_need", "no_plan_block", "strong_sun",
})


def _thin_sun_held(solar: "ChargerDecision", t: Any, why: str,
                   in_session: bool) -> "Optional[ChargerDecision]":
    """(#1440) The sun-only IDLE, saying why the thin-sun rule held back —
    or None, and the sun-only reason stands. The decision is unchanged:
    only its reason."""
    if why in THIN_SUN_NOT_ASKED:
        return None
    if not (getattr(t, "in_block", False) or in_session):
        return None
    reason = f"{solar.reason} — thin sun held: {why}"
    code = THIN_SUN_HELD_CODES.get(why)
    if code is None:
        return replace(solar, reason=reason)
    return replace(solar, reason=reason, reason_code=code, reason_params={})


def _thin_sun_top_up(view: "ChargerView",
                     solar: "ChargerDecision") -> "Optional[ChargerDecision]":
    """(#1411) The thin-sun rule, live: charge at the minimum on the spare
    sun plus the grid, for the "At least" only — or None, and the caller's
    sun-only answer stands.

    The same question the planner asks of a thin sun slot
    (``energy_planner._sun_grid``), through the same functions in
    ``thin_sun``: an export price the user gave, a blended price below the
    cheapest hour still open to the car, no strong sun coming that would do
    it for free, the battery not taking that sun, room under the peak limit.

    Only ever lifts an IDLE: sun that reaches the minimum charges by itself
    and is never traded for a grid top-up. The top-up is the shared seam
    (``night_top_up_decision``) — plan hold, deadline floor and the
    peak-managed rate apply here exactly as at night.
    """
    if solar.intent is not ChargerIntent.IDLE:
        return None
    f = view.fleet
    cfg = view.config if isinstance(view.config, dict) else {}
    min_amps = effective_min_amps(cfg, SolarOnlyMode.MIN_AMPS_FALLBACK)
    phases = int(cfg.get("ev_phases", SolarOnlyMode.PHASES_FALLBACK))
    voltage = int(cfg.get("ev_voltage", SolarOnlyMode.VOLTAGE_FALLBACK))
    min_w = float(predict_watts(view.wpa_table, min_amps, phases * voltage))
    # The sun that would otherwise leave through the meter: what the house
    # and a charging battery take is not spare.
    sun_w = max(0.0, float(self_consumption_surplus_w(view)))
    room_w = None
    _allowed = getattr(f, "peak_slot_allowed_w", None)
    if _allowed is not None:
        room_w = max(0.0, float(_allowed) - float(f.grid_import_w or 0.0)
                     - float(getattr(f, "peak_committed_w", 0.0) or 0.0))
    t: Any
    t = getattr(view, "thin_sun", None)
    # Drawing now, in a session THIS rule started (the coordinator times
    # it): the "keep running" thresholds and the minimum block apply.
    drawing = bool(view.power.charging and view.power.power_w > 100.0)
    in_session = drawing and getattr(t, "session_s", None) is not None
    # The pack's own gate: above its buffer AND spare sun past
    # ``battery_assist_min_surplus_w`` it may feed the car — below either,
    # ``decide_battery`` holds it to the house load. No start there; a
    # running session keeps going a little past the gate, so the car does
    # not stop while the sun grows.
    _gate_w = float(getattr(f, "battery_assist_min_surplus_w", 0.0) or 0.0) + (
        PACK_GATE_RUN_EXTRA_W if in_session else 0.0)
    # The two hard limits only this layer can see (``thin_sun.HARD_LIMITS``).
    hard = None
    if (getattr(f, "peak_state", "normal") or "normal") in ("shedding", "emergency"):
        hard = "peak_limit"
    elif drawing:
        # The pack discharging more than the house draws is feeding the car.
        _fed_w = float(f.battery_discharge_w or 0.0) - float(f.home_w or 0.0)
        _below = (getattr(f, "battery_soc_known", True)
                  and float(f.battery_soc) < float(f.buffer_soc))
        if _fed_w > (PACK_FEEDS_CAR_BELOW_BUFFER_W if _below else PACK_FEEDS_CAR_W):
            hard = "battery_pays"
    fires, why = thin_sun_verdict(
        t, sun_w=sun_w, min_w=min_w,
        need_kwh=view.target_kwh,
        battery_charge_w=float(f.battery_charge_w or 0.0),
        grid_room_w=room_w,
        pack_could_pay=(not _assist_blocked_why(f) and sun_w >= _gate_w),
        running=drawing, hard=hard)
    if not fires:
        return _thin_sun_held(solar, t, why, in_session)
    grid = night_top_up_decision(view, solar.mode or "solar_plus_cheap", phase="day (thin sun)")
    if grid.intent is not ChargerIntent.CHARGE_AT_AMPS:
        # the plan holds, or the floor is met: its word (#1440), on the
        # sun-only answer's IDLE
        if grid.intent is ChargerIntent.IDLE and grid.reason_code:
            return replace(solar, reason=grid.reason,
                           reason_code=grid.reason_code,
                           reason_params=dict(grid.reason_params or {}))
        return None
    if t.export_price is not None and t.import_now is not None \
            and t.cheapest_later is not None:
        blend = blended_price(sun_w, min_w, t.export_price, t.import_now)
        priced = (f"{blend:.3f}/kWh against {float(t.cheapest_later):.3f}/kWh "
                  f"for the cheapest later hour")
    else:
        priced = "prices not read this cycle"
    held = {"held": " (minimum block: holding)",
            "bridged": " (price gap: bridged)"}.get(why, "")
    return replace(
        grid,
        # The rule priced the MINIMUM (every watt above it is pure grid at
        # a price that is not cheap), so a thin-sun session runs at the
        # minimum whatever rate a night plan left on the view. One
        # exception: a real deadline by day (*Finish by departure*) keeps
        # the floor it computed — a late car is not under-served to save.
        commanded_amps=(grid.commanded_amps
                        if getattr(view, "departure_floor", False)
                        else min_amps),
        reason=(f"{grid.reason} — thin sun {_cw(sun_w)}W + grid: "
                f"{priced}{held}"),
        reason_code=RC.CHARGER_SUN_PLUS_GRID,
        reason_params={},
    )


def _no_cheaper_priced(t: Any, why: str) -> str:
    """(#1469) The reason's tail: the two prices compared, or that the
    charge is held for its minimum block."""
    if why == "held":
        # CAUSE: no_cheaper_hour_verdict returned "held" — session_s is
        # below min_block_s for a charge this step started
        return "no cheaper hour: minimum block, holding"
    # CAUSE: the verdict fired "ok" — waiting_gains_nothing compared
    # t.import_now with t.cheapest_later, both known (checked before)
    return (f"no cheaper hour before the deadline: {float(t.import_now):.3f}"
            f"/kWh now, cheapest later {float(t.cheapest_later):.3f}/kWh")


def _no_cheaper_hour_top_up(view: "ChargerView",
                            solar: "ChargerDecision") -> "Optional[ChargerDecision]":
    """(#1469) Sun + tariff by day, battery help on or off: the plan booked the
    car's grid share in a block open NOW because no hour before its
    deadline is cheaper (``thin_sun.waiting_gains_nothing``). Waiting buys
    nothing, so charge at the minimum now — the part the forecast sun covers
    the packer already left to the sun. None, and the caller's answer
    stands, everywhere else.

    Only lifts an IDLE (sun that charges by itself is never traded for the
    grid). The top-up is the shared seam (``night_top_up_decision``): plan
    hold, the floor met and the deadline sizing apply as at night. The hard
    limits are the thin-sun rule's: the peak limit shedding, the pack
    feeding the car, the pack free to feed it.
    """
    if solar.intent is not ChargerIntent.IDLE:
        return None
    t = getattr(view, "thin_sun", None)
    if t is None:
        return None
    f = view.fleet
    cfg = view.config if isinstance(view.config, dict) else {}
    min_amps = effective_min_amps(cfg, SolarOnlyMode.MIN_AMPS_FALLBACK)
    drawing = bool(view.power.charging and view.power.power_w > 100.0)
    hard = None
    if (getattr(f, "peak_state", "normal") or "normal") in ("shedding", "emergency"):
        hard = "peak_limit"
    elif drawing:
        _fed_w = float(f.battery_discharge_w or 0.0) - float(f.home_w or 0.0)
        _below = (getattr(f, "battery_soc_known", True)
                  and float(f.battery_soc) < float(f.buffer_soc))
        if _fed_w > (PACK_FEEDS_CAR_BELOW_BUFFER_W if _below else PACK_FEEDS_CAR_W):
            hard = "battery_pays"
    sun_w = max(0.0, float(self_consumption_surplus_w(view)))
    _gate_w = float(getattr(f, "battery_assist_min_surplus_w", 0.0) or 0.0)
    fires, why = no_cheaper_hour_verdict(
        t, need_kwh=view.target_kwh, running=drawing,
        pack_could_pay=(not _assist_blocked_why(f) and sun_w >= _gate_w),
        hard=hard)
    if not fires:
        return None
    grid = night_top_up_decision(view, solar.mode or "solar_plus_cheap",
                                 phase="day (no cheaper hour)")
    if grid.intent is not ChargerIntent.CHARGE_AT_AMPS:
        if grid.intent is ChargerIntent.IDLE and grid.reason_code:
            return replace(solar, reason=grid.reason,
                           reason_code=grid.reason_code,
                           reason_params=dict(grid.reason_params or {}))
        return None
    return replace(
        grid,
        # at the minimum, like a thin-sun session; a real deadline by day
        # (*Finish by departure*) keeps the floor it computed
        commanded_amps=(grid.commanded_amps
                        if getattr(view, "departure_floor", False)
                        else min_amps),
        reason=(f"{grid.reason} — {_no_cheaper_priced(t, why)}"),
        reason_code=RC.CHARGER_NO_CHEAPER_HOUR,
        reason_params={},
    )


class SolarPlusCheapMode(ModeStrategy):
    """During day: solar_only behaviour, but pauses during
    expensive tariff windows. At night: charge during the
    cheapest hours only (#247).
    """

    def decide(self, view: ChargerView) -> ChargerDecision:
        f = view.fleet
        cid = view.power.charger_id

        if view.power.car_absent:
            return ChargerDecision(
                charger_id=cid, mode="solar_plus_cheap",
                intent=ChargerIntent.IDLE,
                # CAUSE: car_absent above — the plug answers "no car" (#1471)
                reason="solar_plus_cheap: no car plugged in",
                reason_code=RC.CHARGER_NO_CAR,
            )

        # (#1381 D23) Day: the sun-only answer through the ONE day rule
        # of Sun + tariff (``_sun_tariff_day``) — the same rule the
        # battery-help variant (min_plus_solar) runs.
        if not f.is_night:
            return _sun_tariff_day(
                view, "solar_plus_cheap",
                _relabel(_SOLAR_ONLY.decide(view), "solar_plus_cheap",
                         f"solar_plus_cheap day: tariff={f.tariff_level}"))

        # Night → the shared night decision, which consults the planning
        # layer's verdict for EVERY mode (#638). This mode used to carry
        # its own private copy of that check, reading
        # ``config["_tariff_wait"]``; it was the only one that did, and
        # the two siblings that didn't charged straight through the plan.
        # One seam, no per-mode copies to keep in sync.
        return _MIN_PLUS_SOLAR._decide_night(view, "solar_plus_cheap")  # (#1376) own label


# ─────────────────────────────────────────────────────────────────
# Dispatcher
# ─────────────────────────────────────────────────────────────────

_OFF = OffMode()
_ALWAYS_MAX = AlwaysMaxMode()
_SOLAR_ONLY = SolarOnlyMode()
_MIN_PLUS_SOLAR = MinPlusSolarMode()
_SOLAR_PLUS_BATTERY = SolarPlusBatteryMode()
_SOLAR_PLUS_CHEAP = SolarPlusCheapMode()

MODE_STRATEGIES: Dict[str, ModeStrategy] = {
    "off": _OFF,
    "always_max": _ALWAYS_MAX,
    "solar_only": _SOLAR_ONLY,
    "solar_plus_battery": _SOLAR_PLUS_BATTERY,
    "min_plus_solar": _MIN_PLUS_SOLAR,
    "solar_plus_cheap": _SOLAR_PLUS_CHEAP,
}



def clamp_to_peak_slot(result: ChargerDecision, view: ChargerView) -> Any:
    """(#864) Tighten a charging offer so the 15-minute slot lands on target.

    FLEET-WIDE. The allowance is one budget for the whole house, so a second
    charger must see what the first already claimed this cycle — otherwise
    each computes the full headroom and takes it. Reproduced on review: two
    idle 3-phase chargers, a 6000 W target and a 500 W baseline, each landing
    7 A for a combined 10160 W — 69 % over the target the guard defends.

    ``peak_committed_w`` is the running total the per-charger loop
    accumulates, exactly as ``solar_committed_w`` already does for the solar
    cascade ("lower-priority chargers see only the surplus this one didn't
    take"). One budget, one accumulator, same shape.

    (#1069) When the room left cannot carry the effective minimum, the
    answer is a PAUSE, not the minimum: an IDLE stamped ``peak_paused``. It
    used to floor at 6 A, so against a limit near 6 A (≈ 4.1 kW, a §14a
    4.2 kW cap) the car sat over the limit and flipped with every cycle's
    room. The pause is transient (``bridgeable``): the stability layer holds
    the car for the user's disable delay before it stops and waits the
    enable delay before a restart — one rule for surplus and peak. A car
    that is not drawing is offered a restart only with room for its minimum
    PLUS the peak hysteresis, so the restart cannot land straight back on
    the edge. The hard stop stays with #747's EMERGENCY, which runs after
    and wins.
    """
    _allowed = getattr(view.fleet, "peak_slot_allowed_w", None)
    if _allowed is None or result.intent not in (
            ChargerIntent.CHARGE_AT_AMPS, ChargerIntent.CHARGE_MAX):
        return result
    # grid_import includes THIS charger's current draw — credit it back, or
    # the guard ratchets its own offer to zero cycle over cycle. Only the
    # grid-fed share can be credited (solar-covered draw never touched the
    # meter).
    # (#1580) …on the meter's clock. Right after SEM changes the current the
    # meter already carries the new draw, and the charger's reading (median
    # of three, the charger's own poll) the old one: read as is, the car's
    # own raise looked like the house, the clamp took it back at once, and
    # the car went 6 ↔ 8 A every 40 s. ``own_step_w`` is that unseen part.
    _this_w = max(0.0, float(getattr(view.power, "power_w", 0.0) or 0.0)
                  + float(getattr(view.power, "own_step_w", 0.0) or 0.0))
    if getattr(view.fleet, "grid_import_known", True):
        _others_w = max(0.0, float(view.fleet.grid_import_w)
                        - min(_this_w, float(view.fleet.grid_import_w)))
        # (#1069) SEM's own forced battery charge is in that reading, and it
        # yields to the car next cycle — room for the car, not a rival.
        _others_w -= min(_others_w, max(0.0, float(
            getattr(view.fleet, "battery_forced_grid_w", 0.0) or 0.0)))
    else:
        # (#906) The meter is blind this cycle: ``grid_import_w`` is the
        # reader's 0.0, so "grid minus this charger" would read the whole
        # house as absent and hand the EV the entire allowance (PROD 02.09:
        # headroom GREW inside a slot averaging 8 kW). The house's own held
        # draw is the honest estimate of what else the slot is carrying.
        _others_w = max(0.0, float(getattr(view.fleet, "home_w", 0.0) or 0.0))
    # …and what higher-priority chargers have ALREADY been offered this
    # cycle but have not yet drawn, so it cannot appear in grid_import.
    _committed_w = max(0.0, float(
        getattr(view.fleet, "peak_committed_w", 0.0) or 0.0))
    _ev_allow_w = max(0.0, float(_allowed) - _others_w - _committed_w)
    _min_a = effective_min_amps(dict(view.config), 6)
    _wpa = (float(view.config.get("ev_phases") or 3)
            * float(view.config.get("ev_voltage") or 230))
    _max_a = int(view.config.get("ev_max_current")
                 or DEFAULT_MAX_CHARGING_CURRENT)
    # (#1069) Room for the minimum, or a pause. A car already drawing keeps
    # going while its minimum fits; a stopped car needs the minimum plus the
    # peak hysteresis, so a restart does not land back on the edge.
    _min_w = predict_watts(view.wpa_table, _min_a, _wpa)
    _drawing = _this_w >= 0.5 * _min_w
    _hyst_w = 0.0 if _drawing else 1000.0 * float(
        view.config.get("peak_hysteresis", DEFAULT_PEAK_HYSTERESIS) or 0.0)
    if _ev_allow_w < _min_w + _hyst_w:
        # (#1568) A pause is waited out (the user's disable delay) only
        # while the slot still has room for the car's minimum. Without that
        # room every second of the wait goes over the limit, and a house
        # load that switches on and off started the wait again each time.
        # "No room" needs the slot itself to run above its target: the
        # house's power of this moment alone is no verdict on 15 minutes.
        _remaining_s = getattr(view.fleet, "peak_slot_remaining_s", None)
        _room_s = room_for_minimum_s(_ev_allow_w, _min_w, _remaining_s)
        _no_room = pause_cannot_wait(
            _room_s, _remaining_s, view.fleet.peak_slot_allowed_w,
            getattr(view.fleet, "peak_slot_aim_w", None))
        return rewrite(
            result, intent=ChargerIntent.IDLE, commanded_amps=0,
            budget_w=0.0, capped_by_limit=True, peak_paused=True,
            bridgeable=not _no_room,
            reason=(f"{result.reason} [peak slot guard: "
                    f"{_ev_allow_w:.0f}W room, {_min_a}A needs "
                    f"{_min_w + _hyst_w:.0f}W — pausing"
                    + (f", room for {_room_s:.0f}s — no wait]" if _no_room
                       else "]")),
            reason_code=RC.CHARGER_PEAK_PAUSE, reason_params={},
        )
    _cap_a = max(_min_a, amps_that_fit(
        view.wpa_table, _ev_allow_w, _wpa, _max_a))
    # Speak only when it BITES: an allowance at or above the hardware
    # maximum is not a clamp, and a reason claiming one would mislead the
    # person reading the observer surface (seen live on .175).
    if _cap_a < _max_a and (
            result.intent is ChargerIntent.CHARGE_MAX
            or result.commanded_amps > _cap_a):
        return rewrite(
            result, intent=ChargerIntent.CHARGE_AT_AMPS,
            commanded_amps=_cap_a,
            budget_w=predict_watts(view.wpa_table, _cap_a, _wpa),
            capped_by_limit=True,   # (#905) lands in one cycle
            reason=(f"{result.reason} [peak slot guard: "
                    f"{_ev_allow_w:.0f}W headroom → {_cap_a}A]"),
            reason_code=RC.CHARGER_PEAK_SLOW, reason_params={},
        )
    return result


def _departure_floor(result: ChargerDecision, view: ChargerView) -> ChargerDecision:
    """(#1308) *Finish by departure*: after the night end, a set Charge by
    still wins. The coordinator made ``deadline_amps`` by day only in that
    gap (``departure_floor``), sized to just make the departure; the shared
    top-up decision charges at it from the grid. The sun keeps the offer
    when it gives at least the floor. Off, the flag is never set and the
    day is what it was. ``off`` and ``always_max`` have nothing to add.

    (#1415) When the joint plan covers the car, its blocks set the floor
    (``ev_overlay``): inside a block the floor is the block's power, and
    outside one the plan holds the grid charge for a later block. A hold
    leaves the sun its whole offer; with no sun the car waits, and the
    reason names the block's start."""
    if (not view.departure_floor or view.fleet.is_night
            or view.deadline_amps <= 0 or view.power.car_absent
            or view.mode in ("off", "always_max")
            or view.target_kwh is None or view.target_kwh <= 0.1):
        return result
    if (result.intent is ChargerIntent.CHARGE_AT_AMPS
            and (view.plan.hold
                 or result.commanded_amps >= view.deadline_amps)):
        return result
    return night_top_up_decision(view, view.mode, phase="day (to departure)")


def peak_limits(result: ChargerDecision, view: ChargerView) -> ChargerDecision:
    """The peak limits, last in ``decide`` and senior to every mode. Its own
    function since (#1538): a decision that keeps a running car going after a
    restart passes the same two limits."""
    # (#864) The PREVENTIVE peak bound — the slot budget, applied to the
    # OFFER before the wire. The reactive machine below (#747) triggers
    # when the rolling average crosses the target, but by then the billed
    # slot average IS the peak: the trigger condition equals the damage
    # condition (live on PROD 29.08: 9.9 kW under a 6.0 kW target, state
    # 'normal' throughout). This bound follows the bill's own arithmetic —
    # what may the rest of the CURRENT 15-min slot import so the slot
    # lands on target — and only ever tightens a charging offer. Floors at
    # the effective minimum, never a proactive idle: stopping cars on a
    # transient is the flap this project spent months killing, and the
    # hard stop stays with #747's EMERGENCY, which runs after and wins.
    result = clamp_to_peak_slot(result, view)

    # (#747) PEAK SHED is a guarantee, senior to every mode — always_max
    # included: its "grid backfill expected" promise ends where the house's
    # peak defense begins. The load manager's actuation exclusion stays
    # (#649: one writer per device); THIS clamp is the compensating control
    # that exclusion always assumed, firing on the FIRST cycle of a shed
    # level — before the LM's delayed progressive shed reaches anyone's
    # freezer. Only real charging offers clamp; idle/disable have nothing
    # to shed.
    peak = getattr(view.fleet, "peak_state", "normal") or "normal"
    if peak in ("shedding", "emergency") and result.intent in (
            ChargerIntent.CHARGE_AT_AMPS, ChargerIntent.CHARGE_MAX):
        if peak == "emergency":
            return cast("ChargerDecision", rewrite(
                result, intent=ChargerIntent.IDLE, commanded_amps=0,
                budget_w=0.0, bridgeable=False,
                # (#940) senior to the contactor's minimum ON: the peak
                # defence is a guarantee, and it opens the relay this cycle.
                safety_stop=True,
                source=_SRC.SRC_PEAK_EMERGENCY, klass=_SRC.CommandClass.SAFETY,   # (#1381) CommandClass.SAFETY
                reason=f"{result.reason} [peak EMERGENCY — EV sheds first]",
                reason_code=RC.CHARGER_PEAK_STOP, reason_params={},
            ))
        min_a = effective_min_amps(dict(view.config), 6)
        if (result.intent is ChargerIntent.CHARGE_MAX
                or result.commanded_amps > min_a):
            wpa = (float(view.config.get("ev_phases") or 3)
                   * float(view.config.get("ev_voltage") or 230))
            return cast("ChargerDecision", rewrite(
                result, intent=ChargerIntent.CHARGE_AT_AMPS,
                commanded_amps=min_a,
                budget_w=predict_watts(view.wpa_table, min_a, wpa),
                capped_by_limit=True,   # (#905) a shed order is not a preference
                reason=f"{result.reason} [peak SHEDDING — clamped to {min_a}A]",
                reason_code=RC.CHARGER_PEAK_SLOW, reason_params={},
            ))
    return cast("ChargerDecision", result)


def decide(view: ChargerView) -> ChargerDecision:
    """Compute the per-charger per-cycle decision.

    Pure function. Dispatches by ``view.mode`` to the matching
    :class:`ModeStrategy`. Unknown modes fall back to ``off``
    (DISABLE) — loud failure mode is preferable to charging from
    grid when the user didn't ask for it.
    """
    # Max-SOC ceiling — stop in EVERY mode once the car hits its
    # configured max target (#548). The ceiling is computed upstream
    # (``_calculate_remaining_need(bound="max")``); previously it only
    # reached the retired ChargingStateMachine (soc_limit_active →
    # SOLAR_TARGET_REACHED), which the per-charger decision clobbered, so
    # the EV charged past the max SOC during solar surplus. Guard before
    # mode dispatch so solar_only / min_plus_solar / always_max /
    # solar_plus_cheap all honour it. Skip while disconnected so a stale
    # ceiling can't suppress the "idle — disconnected" reason.
    # (#898) Off is hands-off before any guard: a ceiling, a disconnect or
    # a night gate has nothing to police on a charger SEM does not command.
    if view.mode == "off":
        return _OFF.decide(view)

    if view.soc_ceiling_reached and not view.power.car_absent:
        # Max SOC/target is a STRUCTURAL stop — never bridge it.
        return ChargerDecision(
            charger_id=view.power.charger_id, mode=view.mode,
            intent=ChargerIntent.IDLE, bridgeable=False,
            reason=f"{view.mode}: max SOC/target reached — stop charging (#548)",
            reason_code=RC.CHARGER_FULL,
        )

    strategy = MODE_STRATEGIES.get(view.mode)
    if strategy is None:
        _LOGGER.error(
            "decide: unknown mode %r for charger %s — falling back to OFF",
            view.mode, view.power.charger_id,
        )
        return _OFF.decide(view)
    result = strategy.decide(view)
    result = _departure_floor(result, view)
    # Single source of truth for the stability bridge (#461): classify an
    # IDLE as transient (hold) vs structural (stop now) HERE, where the SoC /
    # surplus / tariff data lives, and stamp it on the decision. The bridge
    # reads ``decision.bridgeable`` instead of re-deriving it. CHARGE/DISABLE
    # decisions keep the default (bridgeable=True, irrelevant to them).
    # Only DAY idles matter: the stability bridge bypasses at night (the night
    # planner owns start/stop), so classifying a night idle would just append a
    # misleading "[structural: sun gone]" to "target reached" / "waiting for
    # cheaper". Leave night idles at the default bridgeable=True (ignored).
    if result.intent is ChargerIntent.IDLE and not view.fleet.is_night:
        bridgeable, why = _idle_bridgeable(view)
        if bridgeable:
            result = rewrite(result, bridgeable=True,
                             reason_code=result.reason_code)
        else:
            # (#1174) a label on the idle, not a new why. (#1471) Only for a
            # car that is plugged in and waits: with no car the label was
            # glued onto "no car plugged in" ("… [structural: below the solar
            # minimum]", PROD 05.12) — the flag stays, the words do not.
            label = (f"{result.reason} [structural: {why}]"
                     if not view.power.car_absent else result.reason)
            result = rewrite(
                result, bridgeable=False,
                reason=label,
                reason_code=result.reason_code,
            )

    return peak_limits(result, view)
