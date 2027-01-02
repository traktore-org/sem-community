"""#804 Phase A — the observe-only phase model. Pure: values in, values out.

evcc's field history (researched on the issue) says phase handling fails
in two places: capability INFERENCE (their #30143 — a wallbox running 3p
at boot was inferred "can't switch" from its current state) and
mid-charge switching quirks. SEM's answer to the first is here: the
capability is an ENTITY THE USER NAMES (``ev_phase_switch_entity``), and
this module only validates the declaration — it never probes and never
infers.

The active-phase ESTIMATE is the #716 measured-W/A model made
phase-aware: a charger's real draw over its commanded amps is
volts-actually-in-use, and that over the per-phase voltage ≈ active
phases. It both detects the car's actual phase use (a 3p wallbox feeding
a 1p car reads 1) and confirms a commanded switch physically took —
evcc needs a separate GetPhases poll for the same fact.

Phase A ships INERT (gate 4): nothing here — or in its callers — writes
to the named entity. Phases B-D (manual select, reactive auto, planner
block-boundary switching) build on this observation layer.
"""

from __future__ import annotations

import math as _math

from typing import Callable, Optional, Tuple, Any

from ..utils.select_option import listed_option


# Below this draw the reading is ramp-up or trickle, not a measurement —
# same floor the W/A EMA uses (#638).
PHASE_MIN_WATTS = 400.0

# A phase estimate needs a commanded current to divide by.
PHASE_MIN_AMPS = 1

# The only domains that can PERFORM a phase switch. go-e exposes a
# select (``psm``), KEBA's X-series a number via Modbus, openWB a
# switch. A sensor is a reading, not an actuator — naming one is a
# config error worth surfacing.
PHASE_SWITCH_DOMAINS = ("select", "number", "switch",
                        "input_select", "input_number", "input_boolean")


#: (#1412) A charge known to run on one phase stays "one phase" while its
#: draw is within this factor of what one phase carries at the offer.
#: The estimate reads 2 from 5 % over nameplate, and a 1-phase car on a
#: 245 V grid draws 6.5 % over 230 V nameplate. 1.2 covers 253 V plus 5 %
#: metering, and a draw inside it exceeds the sized amps by 20 % at most —
#: three phases at the same offer read 3.0.
ONE_PHASE_DRAW_TOLERANCE = 1.2


def estimate_active_phases(
    watts: Optional[float],
    amps: Optional[int],
    voltage: float,
    one_phase: bool = False,
) -> Optional[int]:
    """Active phases from measured draw, or None when not measurable.

    Clamped to 1..3: a wrong amps reading must not invent a five-phase
    charger, and efficiency losses must not read as zero phases.

    ``one_phase`` (#1412, #1494): the charger is known to run on one phase
    — SEM believes one, or the charger's own setting reads one. A draw
    within ``ONE_PHASE_DRAW_TOLERANCE`` of one phase then reads 1, not the
    2 a grid above 230 V gives. A draw past it still reads 2 or 3.
    """
    if watts is None or amps is None:
        return None
    if float(watts) < PHASE_MIN_WATTS or int(amps) < PHASE_MIN_AMPS:
        return None
    if voltage <= 0:
        return None
    ratio = float(watts) / float(amps) / float(voltage)
    # One phase carries at most ``amps × voltage`` watts, so the draw sets
    # a hard LOWER bound on the phase count. A car using less than the
    # offer drags the bare ratio down — live on PROD a Zoe at a 32 A offer
    # drew 10.15 kW (~15 A × 3 phases) and the ratio read "1-phase",
    # physically impossible at 7.36 kW per phase. The floor makes partial
    # draw read the honest lower bound (an ambiguous 2 keeps the auto
    # planner quiet); the ratio converges to exact truth whenever the car
    # actually uses the offer. 5% metering tolerance keeps a full-offer
    # 1-phase car from reading as 2. At deep partial draw the count is
    # fundamentally under-determined from watts+offer alone — the bound
    # is the most the physics can honestly say.
    floor = _math.ceil(ratio * 0.95)
    est = max(1, min(3, max(round(ratio), floor)))
    if est == 2 and one_phase and ratio <= ONE_PHASE_DRAW_TOLERANCE:
        return 1
    return est


#: (#1407) A phase carries the charge from this current up — the same 1 A
#: evcc counts a phase as active from. An idle phase reads a few hundredths
#: of an amp (#1407: 0.02–0.04 A beside a 7.26 A phase).
PHASE_LEG_ACTIVE_A = 1.0

#: (#1407) Above this the charger's power says a charge flows — the same
#: line the cards draw "charging" from.
PHASE_LEG_FLOW_W = 50.0


def phases_from_leg_currents(
    currents: Any, power_w: float | None = None,
) -> Tuple[Optional[float], Optional[int]]:
    """(#1407) (amps, phases) from the charger's own current on each phase.

    amps is the highest phase current (what one phase carries); phases the
    count of phases at or above ``PHASE_LEG_ACTIVE_A``. With no phase at
    that current the car draws nothing, so the count is None ("cannot
    tell"), not 0, and amps still says how little flows. (None, None) when
    there is no reading at all.

    ``power_w`` is the charger's power this cycle. When it and the phases
    disagree on whether a charge flows, one of them lags (a cloud poll, a
    faster meter), and neither answer is shown: (None, None). Without it
    the phases alone decide.
    """
    vals = []
    for c in currents or ():
        try:
            v = abs(float(c))
        except (TypeError, ValueError):
            return None, None
        if not _math.isfinite(v):
            return None, None
        vals.append(v)
    if not vals:
        return None, None
    active = sum(1 for v in vals if v >= PHASE_LEG_ACTIVE_A)
    if power_w is not None:
        try:
            p = float(power_w)
        except (TypeError, ValueError):
            p = None
        if p is not None and _math.isfinite(p) \
                and (p > PHASE_LEG_FLOW_W) != (active > 0):
            return None, None
    return round(max(vals), 1), (active or None)


# Per-domain default values for the 1p/3p positions. select has NO
# default: its option strings are the device's own vocabulary (go-e's
# psm speaks numbers-as-modes, others speak words) — never guessed.
_SWITCH_VALUE_DEFAULTS = {
    "number": ("1", "3"),
    "input_number": ("1", "3"),
    "switch": ("off", "on"),
    "input_boolean": ("off", "on"),
}


def resolve_switch_values(entity_id: str, cfg: dict[str, Any]) -> tuple[Any | str | None, Any | str | None, bool]:
    """The (value_1p, value_3p, ready) triple for the named entity.

    Explicit ``ev_phase_switch_value_1p``/``_3p`` config wins (go-e's
    psm number uses 2 for 3-phase, so even number defaults are only
    defaults). ready=False when a required value is missing.
    """
    domain = str(entity_id or "").split(".", 1)[0]
    d1, d3 = _SWITCH_VALUE_DEFAULTS.get(domain, (None, None))
    v1 = cfg.get("ev_phase_switch_value_1p") or d1
    v3 = cfg.get("ev_phase_switch_value_3p") or d3
    return v1, v3, bool(v1 and v3)


#: (#1412) Cycles in a row a switch value must sit outside a real range
#: before SEM says so. One odd reading (an entity that answers 0 to 1 until
#: its first poll) is not a wrong setting.
PHASE_VALUES_STRIKES = 6

#: (#1412) Phase switches written to one charger per day while it is at rest.
#: They cost the contactor nothing and do not count toward the per-session
#: cap, so something else must keep a broken charger — one that takes the
#: write and does not switch, or a plan that flips — from being written all
#: day. A normal day is two (the thin-sun start, the night return).
PHASE_REST_SWITCHES_PER_DAY = 6

#: (#1412) Drawing cycles in a row that must show ONE phase carrying the
#: charge, on a charger set to three, before the car is called a one-phase
#: car for the plug-in. One cycle is one stale leg sensor: a three-phase
#: car then lost its scale-down and its idle start until the unplug.
ONE_PHASE_CAR_CYCLES = 6

#: (#1412) The phase belief belongs to one plug-in. Unplugged this long, it
#: is forgotten: the next car, or a change made on the charger itself, must
#: not start sized for the car before. A blink of the plug sensor is shorter.
PHASE_BELIEF_UNPLUG_S = 30.0

#: (#1412) …and so is a belief the tick has not looked at for an hour (the
#: charger was away, or another system drove it).
PHASE_BELIEF_ABSENCE_S = 3600.0


def active_phases(charger_cfg: dict[str, Any], believed: Any, capable: bool = True) -> Optional[int]:
    """(#1412) The phase count a charger runs on NOW, or None.

    A charger that changes phases has no fixed count: what SEM set, or
    measured, is the one this cycle's amps run on. ``believed`` is the
    tick's belief for this charger. None for a charger that cannot switch
    (its configured count is the truth) and while nothing is known — the
    caller then keeps the configured count. 2 is no phase count SEM sets.

    ``capable``: the switch is there and can be written (the tick's
    ``ready``). Phase switching turned on over a missing entity, or one
    without its two values, switches nothing — such a charger reads its
    configured count, exactly as one with switching off.
    """
    if not capable or not isinstance(charger_cfg, dict) \
            or not charger_cfg.get("ev_phase_switching_enabled", False):
        return None
    return int(believed) if believed in (1, 3) else None


def _own_charger_cfg(coord: Any, cid: str, cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    """This charger's config row: the one given, else its row in
    ``ev_chargers``, else {} (an older single-charger install)."""
    if isinstance(cfg, dict):
        return cfg
    reader = getattr(coord, "_ev_charger_cfg", None)
    if callable(reader):
        try:
            got = reader(cid)
        except Exception:  # noqa: BLE001 — a reading, never fatal
            got = None
        if isinstance(got, dict):
            return got
    for row in (getattr(coord, "config", None) or {}).get("ev_chargers") or []:
        if isinstance(row, dict) and str(row.get("id")) == str(cid):
            return row
    return {}


def active_phases_of(coord: Any, cid: str, cfg: dict[str, Any] | None = None) -> Optional[int]:
    """(#1412) ``active_phases`` for one charger of a coordinator: the
    tick's belief and its word that the switch is there. A module function
    so trace stubs that bind single coordinator methods can call it."""
    cfg = _own_charger_cfg(coord, cid, cfg)
    believed = (getattr(coord, "_phase_believed", None) or {}).get(cid)
    capable = bool((getattr(coord, "_phase_capable", None) or {}).get(cid, False))
    return active_phases(cfg, believed, capable)


def running_phases(coord: Any, cid: str, cfg: dict[str, Any] | None = None) -> int:
    """(#1476) The phase count this charger's amps run on now: what SEM set
    or measured for a charger that changes phases, else its configured
    count (its own row, then the flat key, then 3).

    The one reader for the watts a charger's amps buy. ``decide()`` prices
    on this count (``build_charger_view(active_phases=…)``); a check that
    took the configured count instead asked a charger on one phase for
    three phases' power — 4140 W to start a 1380 W charge."""
    cfg = _own_charger_cfg(coord, cid, cfg)
    now = active_phases_of(coord, cid, cfg)
    if now:
        return now
    flat = getattr(coord, "config", None) or {}
    try:
        count = int(cfg.get("ev_phases") or flat.get("ev_phases") or 3)
    except (TypeError, ValueError):
        count = 3
    return count if count > 0 else 3


def changed_switch_values_problem(states_get: Callable[..., Any], before: dict[str, Any], after: dict[str, Any]) -> str | None:
    """(#1412) Why a 1-phase or 3-phase value that is being SAVED does not
    fit its number entity, or None. The one check for every place the two
    values are written: the add and edit forms and ``set_option`` (the
    dashboard).

    Only a value this save changes is judged. The dashboard saves one field
    at a time, so a stored misfit must not block the fix of the other value,
    and an edit of something else must not be held up by an old one. No real
    range (entity missing, not loaded, no ``min``/``max``): no verdict.
    """
    before = before if isinstance(before, dict) else {}
    after = after if isinstance(after, dict) else {}
    entity = after.get("ev_phase_switch_entity")
    if not entity:
        return None
    typed = {}
    for key in ("ev_phase_switch_value_1p", "ev_phase_switch_value_3p"):
        val = after.get(key)
        typed[key] = (val if val not in (None, "") and val != before.get(key)
                      else None)
    if not any(v is not None for v in typed.values()):
        return None
    try:
        state = states_get(entity)
    except Exception:  # noqa: BLE001 — no state machine, no verdict
        return None
    return switch_values_problem(
        entity, typed["ev_phase_switch_value_1p"],
        typed["ev_phase_switch_value_3p"], entity_bounds(state))


def switch_values_problem(entity_id: str, value_1p: Any, value_3p: Any, bounds: tuple[float, float] | None) -> str | None:
    """(#1412) Why the entity cannot take these values, or None.

    A number takes values inside its own range only. An install had 1000
    and 4000 saved for a number that runs from 0 to 32: every switch SEM
    sent was refused, and nothing said so. ``bounds`` is the entity's
    ``(min, max)``, or None when it cannot be read — then nothing is judged.
    Only numbers have a range; a select's options are checked as a pair by
    ``select_values_problem`` (#1610), a switch has two states.
    """
    domain = str(entity_id or "").split(".", 1)[0]
    if domain not in ("number", "input_number") or not bounds:
        return None
    try:
        low, high = float(bounds[0]), float(bounds[1])
    except (TypeError, ValueError, IndexError):
        return None
    if not (_math.isfinite(low) and _math.isfinite(high)) or low > high:
        return None
    for label, raw in (("1 phase", value_1p), ("3 phases", value_3p)):
        if raw is None or raw == "":
            continue
        try:
            val = float(raw)
        except (TypeError, ValueError):
            return f"given {raw} for {label}, which is not a number"
        if not _math.isfinite(val) or not low <= val <= high:
            return (f"given {raw} for {label}, outside its range "
                    f"{low:g} to {high:g}")
    return None


def select_values_problem(hass: Any, entity_id: str, value_1p: Any,
                          value_3p: Any) -> tuple[bool, str | None]:
    """(#1610) ``(asked, problem)`` for a select phase switch: are both
    values options it lists, as SEM would write them (``listed_option``)?

    Judged as a PAIR. One value that maps and one that does not would move
    the charger to one phase and never back: a select that lists
    ``one_phase``/``three_phases`` takes the device code ``1`` and refuses
    a typed ``3``. ``asked`` is False for an entity that is not a select, whose
    options cannot be read, that is unavailable, or with a value missing:
    then nothing is judged. Unavailable: its integration may not be loaded,
    and a label it would translate cannot be read yet.
    """
    domain = str(entity_id or "").split(".", 1)[0]
    if (domain not in ("select", "input_select")
            or value_1p in (None, "") or value_3p in (None, "")):
        return False, None
    from ..utils.select_option import unlisted_options
    try:
        state = hass.states.get(entity_id)
        options = getattr(state, "attributes", {}).get("options")
    except Exception:  # noqa: BLE001 — a reading, never fatal
        return False, None
    if str(getattr(state, "state", "")).strip().lower() in (
            "", "unavailable", "unknown"):
        return False, None
    if not isinstance(options, (list, tuple)) or not options:
        return False, None
    for label, raw in (("1 phase", value_1p), ("3 phases", value_3p)):
        listed = unlisted_options(hass, entity_id, str(raw))
        if listed:
            return True, (f"given {raw} for {label}, which it does not list "
                          f"(it lists {', '.join(listed[:8])})")
    return True, None


def entity_bounds(state: Any) -> tuple[float, float] | None:
    """(#1412) ``(min, max)`` of a number entity's state, or None.

    None unless the entity reports a REAL range: two finite numbers with
    ``min`` below ``max``. 0 to 0 is what an entity answers before it knows
    its range, and judging a value against it would call every value wrong.
    """
    attrs = getattr(state, "attributes", None)
    if not isinstance(attrs, dict):
        return None
    low, high = attrs.get("min"), attrs.get("max")
    if low is None or high is None:
        return None
    try:
        low, high = float(low), float(high)
    except (TypeError, ValueError):
        return None
    if not (_math.isfinite(low) and _math.isfinite(high)) or low >= high:
        return None
    return low, high


def phase_switch_command(entity_id: str, value: str, hass: Any) -> tuple[Any, ...] | None:
    """The one service call a phase switch turns into, or None.

    (domain, service, service_data) — the caller owns the actual call,
    behind the same observer seam as every actuation. (#1039) ``hass`` is
    required, not optional: a select gets the option it LISTS for ``value``,
    never a label, and a caller that left it out would skip that silently.
    """
    domain = str(entity_id or "").split(".", 1)[0]
    if domain in ("select", "input_select"):
        return domain, "select_option", {
            "entity_id": entity_id,
            "option": listed_option(hass, entity_id, str(value))}
    if domain in ("number", "input_number"):
        return domain, "set_value", {
            "entity_id": entity_id, "value": float(value)}
    if domain in ("switch", "input_boolean"):
        service = "turn_on" if str(value).lower() == "on" else "turn_off"
        return domain, service, {"entity_id": entity_id}
    return None


def validate_phase_switch_entity(
    entity_id: Optional[str],
    entity_exists: Callable[[str], bool],
) -> Tuple[Optional[str], Optional[bool]]:
    """Validate the user-named switch entity: (configured, valid).

    Unconfigured is (None, None) — absence of the capability is not an
    error. Configured-but-missing or a non-actuator domain is
    (entity_id, False): the declaration is surfaced as broken instead of
    silently accepted.
    """
    if not entity_id:
        return None, None
    domain = str(entity_id).split(".", 1)[0]
    if domain not in PHASE_SWITCH_DOMAINS:
        return entity_id, False
    return entity_id, bool(entity_exists(entity_id))


# ── (#1015) Phases set by one current per phase ─────────────────────────
#
# Some chargers have no phase switch to name. They take one current PER
# PHASE through a service, and a phase at 0 A is off. The phase choice and
# the current are then ONE command: 1-phase at N A is (N, 0, 0), 3-phase is
# (N, N, N). Pure: the caller owns the call, behind the device's one seam.

def phase_currents(amps: float, phases: int) -> Optional[Tuple[int, int, int]]:
    """The three per-phase currents for ``amps`` on ``phases`` (1 or 3).

    None for anything else — and for a current that is not positive: a stop
    is never (0, 0, 0) on this path. A limit a box keeps would lock it
    (#976); the stop stays the charger's own stop.
    """
    try:
        a = int(round(float(amps)))
    except (TypeError, ValueError):
        return None
    if a <= 0 or phases not in (1, 3):
        return None
    return (a, a, a) if phases == 3 else (a, 0, 0)


def phases_from_readback(attributes: Any, endings: tuple[Any, ...] = ("p1", "p2", "p3")) -> Optional[int]:
    """Phases the box says it took, from a per-phase read-back's attributes.

    1 or 3 when it can be read; None when it cannot (no attributes, a value
    that is not a number, two phases on, all off). None is "could not read",
    never "not switched" — the caller compares a number, not an absence.
    """
    if not isinstance(attributes, dict):
        return None
    values = []
    for end in endings:
        hit = [v for k, v in attributes.items()
               if str(k).lower().endswith(str(end).lower())]
        if len(hit) != 1:
            return None
        try:
            values.append(float(hit[0]))
        except (TypeError, ValueError):
            return None
    on = sum(1 for v in values if v > 0)
    if on == 3:
        return 3
    if on == 1 and values[0] > 0:
        return 1
    return None
